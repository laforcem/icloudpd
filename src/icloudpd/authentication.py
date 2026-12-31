"""Handles username/password authentication and two-step authentication"""

import logging
import sys
import time
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from icloudpd.login_confirmation import LoginConfirmation
from icloudpd.mfa_provider import MFAProvider
from icloudpd.password_provider import PasswordProvider
from icloudpd.status import Status, StatusExchange
from pyicloud_ipd.base import PyiCloudService
from pyicloud_ipd.exceptions import (
    PyiCloudFailedLoginException,
    PyiCloudFailedMFAException,
    PyiCloudMFATimeoutException,
)

# Upper bound on how long a single account may hold up the whole run waiting for a
# human to start 2FA and enter a code. Apple's auth session goes stale well before this,
# so a late tap is handled by re-logging in (see _trigger_push_with_relogin).
MFA_WAIT_TIMEOUT_SECONDS = 6 * 60 * 60


def prompt_int_range(message: str, default: str, min_val: int, max_val: int) -> int:
    """Prompt user for integer input within a range, similar to click.IntRange"""
    while True:
        try:
            from foundation.string_utils import strip

            response = strip(input(f"{message} [{default}]: ")) or default
            value = int(response)
            if min_val <= value <= max_val:
                return value
            else:
                print(f"Invalid input: {value} is not in the range {min_val}-{max_val}")
        except ValueError:
            print(f"Invalid input: '{response}' is not a valid integer")


def prompt_string(message: str) -> str:
    """Prompt user for string input"""
    return input(f"{message}: ")


# Pure validation functions for 2FA input
def is_empty_string(input: str) -> bool:
    """Check if input is empty string"""
    return input == ""


def is_valid_device_index(input: str, device_count: int, alphabet: str) -> bool:
    """Check if input is a valid device index"""
    is_single_char = len(input) == 1
    is_in_alphabet = input in alphabet
    is_valid_index = alphabet.index(input) <= device_count - 1 if input in alphabet else False

    return is_single_char and is_in_alphabet and is_valid_index


def is_valid_six_digit_code(input: str) -> bool:
    """Check if input is a valid six-digit code"""
    return len(input) == 6 and input.isdigit()


def echo(message: str) -> None:
    """Print message to stdout, similar to click.echo"""
    print(message)


def authenticator(
    logger: logging.Logger,
    domain: str,
    password_providers: dict[str, tuple[Callable[[str], str | None], Callable[[str, str], None]]],
    mfa_provider: MFAProvider,
    status_exchange: StatusExchange,
    username: str,
    notificator: Callable[..., None],
    response_observer: Callable[[Mapping[str, Any]], None] | None = None,
    cookie_directory: str | None = None,
    client_id: str | None = None,
    adp_web_access: bool = False,
    ignore_indexing_state: bool = False,
    mfa_auto_push: bool = True,
    login_confirmation: LoginConfirmation = LoginConfirmation.NONE,
    notify_mfa_accepted: Callable[[], None] = lambda: None,
    notify_mfa_rejected: Callable[[str], None] = lambda _error: None,
) -> PyiCloudService:
    """Authenticate with iCloud username and password"""
    logger.debug("Authenticating...")
    valid_password: list[str] = []
    password_sources: list[str] = []
    login_confirmed: list[bool] = []

    def password_provider(username: str, valid_password: list[str]) -> str | None:
        for name, _pair in password_providers.items():
            reader, _ = _pair
            password = reader(username)
            if password:
                valid_password.append(password)
                password_sources.append(name)
                return password
        return None

    def confirmed_password_provider(
        username: str, valid_password: list[str], login_confirmed: list[bool]
    ) -> str | None:
        # PyiCloudService asks for the password only when a fresh login is needed, so this is the
        # last moment before credentials are sent to Apple. It asks once for every login, also
        # when the session expires during the run, so one confirmation never covers two of them
        request_login_confirmation_web(logger, status_exchange, username, notificator)
        login_confirmed.append(True)
        return password_provider(username, valid_password)

    try:
        icloud = PyiCloudService(
            domain,
            username,
            partial(confirmed_password_provider, username, valid_password, login_confirmed)
            if login_confirmation == LoginConfirmation.WEBUI
            else partial(password_provider, username, valid_password),
            response_observer,
            cookie_directory=cookie_directory,
            client_id=client_id,
            ignore_indexing_state=ignore_indexing_state,
        )
    except PyiCloudFailedLoginException as error:
        # which provider gave the password Apple refused, for the hints after the error (#1348)
        error.password_provider = password_sources[-1] if password_sources else None
        raise

    if not icloud:
        raise NotImplementedError("None of providers gave password")

    if valid_password:
        # save valid password to all providers
        for _, _pair in password_providers.items():
            _, writer = _pair
            writer(username, valid_password[0])

    if icloud.requires_2fa:
        logger.info("Two-factor authentication is required (2fa)")
        # Whoever just pressed Start, or entered the password or a code in the web UI, was notified
        # before that, and gets the form for the code in the same place
        somebody_there = (
            bool(login_confirmed)
            or password_sources[-1:] == [PasswordProvider.WEBUI.value]
            or status_exchange.is_attended()
        )
        if not (somebody_there and mfa_provider == MFAProvider.WEBUI):
            notificator()
        if mfa_provider == MFAProvider.WEBUI:

            def relogin() -> None:
                # Don't go through the configured providers: the web UI one would
                # try to move the status machine while we're mid-MFA. We already
                # hold the password the initial login just used.
                if not valid_password:
                    raise PyiCloudFailedMFAException("No password available to log in again")
                icloud.password_provider = lambda: valid_password[0]
                icloud.authenticate(force_refresh=True)

            request_2fa_web(
                icloud,
                logger,
                status_exchange,
                notify_mfa_accepted,
                notify_mfa_rejected,
                relogin,
            )
        else:
            request_2fa(icloud, logger, mfa_auto_push)

    elif icloud.requires_2sa:
        logger.info("Two-step authentication is required (2sa)")
        # The code is only asked for in the terminal, also with --mfa-provider webui
        notificator(webui=False)
        request_2sa(icloud, logger)

    if adp_web_access:
        icloud.request_pcs_consent("photos")

    return icloud


def request_login_confirmation_web(
    logger: logging.Logger,
    status_exchange: StatusExchange,
    username: str,
    notificator: Callable[..., None],
) -> None:
    """Wait for the user to start sign-in from Webui, so MFA prompts only arrive when expected."""
    logger.info(f"Session expired for {username}, waiting for sign-in confirmation in WebUI")
    # when a session expires during a run, nothing says that the password from the web UI was
    # accepted; see get_password_from_webui
    status_exchange.replace_status(Status.VALIDATING_PASSWORD, Status.IDLE)
    if not status_exchange.replace_status(Status.IDLE, Status.NEED_LOGIN_CONFIRMATION):
        raise PyiCloudFailedLoginException(f"Expected IDLE, but got {status_exchange.get_status()}")
    # Nobody has to be called when sign-in is retried right after an attempt in the web UI
    if not status_exchange.is_attended():
        notificator(webui=True, confirmation_needed=True)

    # wait for input
    while not status_exchange.replace_status(Status.LOGIN_CONFIRMED, Status.IDLE):
        time.sleep(1)
    logger.info("Sign-in confirmed in WebUI")


def request_security_key(
    icloud: PyiCloudService, logger: logging.Logger, challenge: Mapping[str, Any]
) -> None:
    """Confirm the login with a security key (FIDO) registered to the account."""
    key_names = ", ".join(challenge.get("keyNames") or [])
    logger.info("This account uses security keys instead of codes")
    names_hint = f" ({key_names})" if key_names else ""
    echo(f"Plug in a security key{names_hint} and touch it")
    if not icloud.confirm_security_key(challenge):
        raise PyiCloudFailedMFAException("Failed to verify the security key")
    logger.info(
        "Great, you're all set up. The script can now be run without "
        "user interaction until 2FA expires."
    )


def request_2sa(icloud: PyiCloudService, logger: logging.Logger) -> None:
    """Request two-step authentication. Prompts for SMS or device"""
    devices = icloud.trusted_devices
    devices_count = len(devices)
    device_index: int = 0
    if devices_count > 0:
        for i, device in enumerate(devices):
            number = device["phoneNumber"]
            alt_name = f"SMS to {number}"
            name = device.get("deviceName", alt_name)
            echo(f"  {i}: {name}")

        device_index = prompt_int_range("Please choose an option:", "0", 0, devices_count - 1)

    device = devices[device_index]
    if not icloud.send_verification_code(device):
        logger.error("Failed to send two-step authentication code")
        sys.exit(1)

    code = prompt_string("Please enter two-step authentication code")
    if not icloud.validate_verification_code(device, code):
        logger.error("Failed to verify two-step authentication code")
        sys.exit(1)
    logger.info(
        "Great, you're all set up. The script can now be run without "
        "user interaction until 2SA expires.\n"
        "You can set up a notification script for when "
        "the two-step authentication expires.\n"
        "(Use --notification-script to configure this.)"
    )


def request_2fa(icloud: PyiCloudService, logger: logging.Logger, auto_push: bool = True) -> None:
    """Request two-factor authentication."""
    devices = icloud.get_trusted_phone_numbers()

    # Accounts with security keys (FIDO) list no trusted phone numbers and get no code
    if not devices:
        security_key_challenge = icloud.get_security_key_challenge()
        if security_key_challenge:
            request_security_key(icloud, logger, security_key_challenge)
            return

    # Trigger push notification to trusted devices before prompting for code.
    # Apple's auth flow (2026+) requires a PUT to /verify/trusteddevice/securitycode
    # to initiate code delivery. Failure is non-fatal — the user can still enter
    # a code if it arrives via another path.
    # With --mfa-no-auto-push the push is skipped, so a device is not prompted
    # when the code is going to be sent by SMS instead. Without a trusted phone
    # number there is no SMS to choose, so the push is sent anyway.
    if not auto_push and devices:
        logger.debug("2FA push notification skipped (--mfa-no-auto-push)")
        logger.info(
            "No prompt was sent to your Apple devices. Pick a phone number to get a text message, "
            "or get a code on a device (Settings > your name > Sign-In & Security > "
            "Get Verification Code)"
        )
    elif not icloud.trigger_push_notification():
        logger.debug("Failed to trigger 2FA push notification, continuing anyway")
    else:
        if not auto_push:
            logger.debug("--mfa-no-auto-push ignored: no trusted phone number to send an SMS to")
        logger.debug("2FA push notification triggered")

    devices_count = len(devices)
    device_index_alphabet = "abcdefghijklmnopqrstuvwxyz"
    if devices_count > 0:
        if devices_count > len(device_index_alphabet):
            raise PyiCloudFailedMFAException("Too many trusted devices for authentication")

        for i, device in enumerate(devices):
            echo(f"  {device_index_alphabet[i]}: {device.obfuscated_number}")

        index_str = f"..{device_index_alphabet[devices_count - 1]}" if devices_count > 1 else ""
        index_or_code: str = ""
        while True:
            from foundation.string_utils import strip_and_lower

            index_or_code = strip_and_lower(
                prompt_string(
                    f"Please enter two-factor authentication code or device index ({device_index_alphabet[0]}{index_str}) to send SMS with a code"
                )
            )

            # Use pure validation functions
            if is_empty_string(index_or_code):
                echo("Empty string. Try again")
                continue

            if is_valid_device_index(index_or_code, devices_count, device_index_alphabet):
                break

            if is_valid_six_digit_code(index_or_code):
                break

            # Handle invalid input cases
            if len(index_or_code) == 1:
                echo(f"Invalid index, should be ({device_index_alphabet[0]}{index_str}). Try again")
                continue
            elif len(index_or_code) == 6:
                echo("Invalid code, should be six digits. Try again")
                continue

            echo(
                f"Should be index ({device_index_alphabet[0]}{index_str}) or six-digit code. Try again"
            )

        if index_or_code in device_index_alphabet:
            # need to send code
            device_index = device_index_alphabet.index(index_or_code)
            device = devices[device_index]
            if not icloud.send_2fa_code_sms(device.id):
                raise PyiCloudFailedMFAException("Failed to send two-factor authentication code")
            while True:
                from foundation.string_utils import strip

                code: str = strip(
                    prompt_string(
                        "Please enter two-factor authentication code that you received over SMS"
                    )
                )
                if len(code) == 6 and code.isdigit():
                    break
                echo("Invalid code, should be six digits. Try again")

            if not icloud.validate_2fa_code_sms(device.id, code):
                raise PyiCloudFailedMFAException("Failed to verify two-factor authentication code")
        else:
            if not icloud.validate_2fa_code(index_or_code):
                raise PyiCloudFailedMFAException("Failed to verify two-factor authentication code")
    else:
        while True:
            from foundation.string_utils import strip

            code = strip(prompt_string("Please enter two-factor authentication code"))
            if len(code) == 6 and code.isdigit():
                break
            echo("Invalid code, should be six digits. Try again")
        if not icloud.validate_2fa_code(code):
            raise PyiCloudFailedMFAException("Failed to verify two-factor authentication code")
    logger.info(
        "Great, you're all set up. The script can now be run without "
        "user interaction until 2FA expires.\n"
        "You can set up a notification script for when "
        "the two-factor authentication expires.\n"
        "(Use --notification-script to configure this.)"
    )


def _trigger_push_with_relogin(
    icloud: PyiCloudService, logger: logging.Logger, relogin: Callable[[], None] | None
) -> bool:
    """Ask Apple to push a 2FA code; on failure, re-login for a fresh auth session and retry once.

    The auth session (scnt / session id) from the initial login goes stale while we
    wait for a human to tap Start 2FA, and Apple then answers the push request with 403.
    """
    if icloud.trigger_push_notification():
        return True
    if relogin is None:
        return False
    logger.info("2FA push request failed; logging in again for a fresh auth session")
    try:
        relogin()
    except Exception as ex:  # best-effort: report the original failure to the user instead
        logger.warning("Re-login before 2FA push failed: %s", ex)
        return False
    return icloud.trigger_push_notification()


def _wait_while_status(status_exchange: StatusExchange, status: Status, deadline: float) -> None:
    while status_exchange.get_status() == status:
        if time.monotonic() >= deadline:
            raise PyiCloudMFATimeoutException(
                "Timed out waiting for two-factor authentication; skipping this account for now"
            )
        time.sleep(0.01)


def request_2fa_web(
    icloud: PyiCloudService,
    logger: logging.Logger,
    status_exchange: StatusExchange,
    notify_mfa_accepted: Callable[[], None],
    notify_mfa_rejected: Callable[[str], None],
    relogin: Callable[[], None] | None = None,
    timeout_seconds: float = MFA_WAIT_TIMEOUT_SECONDS,
) -> None:
    """Request two-factor authentication through Webui."""
    deadline = time.monotonic() + timeout_seconds
    if not status_exchange.replace_status(Status.IDLE, Status.AWAITING_MFA_TRIGGER):
        raise PyiCloudFailedMFAException(f"Expected IDLE, but got {status_exchange.get_status()}")

    while True:
        try:
            # Tight poll (unlike the 1s poll in base.py's password-wait loop) so an
            # HTTP-driven trigger (e.g. a Telegram bot tapping /trigger-push) doesn't
            # add up to a second of visible latency before the push fires.
            _wait_while_status(status_exchange, Status.AWAITING_MFA_TRIGGER, deadline)
        except PyiCloudMFATimeoutException:
            status_exchange.replace_status(Status.AWAITING_MFA_TRIGGER, Status.IDLE)
            raise

        # A caller fast enough to submit a code between our trigger_mfa() and
        # our next check (unrealistic for a human/bot round-trip, but possible
        # under test) may already have moved us to SUBMITTED_MFA_CODE.
        if status_exchange.get_status() not in (
            Status.AWAITING_MFA_CODE,
            Status.SUBMITTED_MFA_CODE,
        ):
            raise PyiCloudFailedMFAException(
                f"Unexpected status while awaiting MFA trigger: {status_exchange.get_status()}"
            )

        # Trigger push notification to trusted devices now that it's been asked for.
        # Apple's auth flow (2026+) requires a PUT to /verify/trusteddevice/securitycode
        # to initiate code delivery.
        if _trigger_push_with_relogin(icloud, logger, relogin):
            logger.debug("2FA push notification triggered")
        else:
            error = "Apple did not send a verification code. Tap Start 2FA to try again."
            logger.warning("Failed to trigger 2FA push notification")
            # Same ordering as the rejected-code path below: notify, then flip status.
            # If a code was already submitted via another path, fail_trigger() returns
            # False and we fall through to validate it.
            if status_exchange.get_status() == Status.AWAITING_MFA_CODE:
                notify_mfa_rejected(error)
                if status_exchange.fail_trigger(error):
                    continue

        # wait for a code to be submitted
        try:
            _wait_while_status(status_exchange, Status.AWAITING_MFA_CODE, deadline)
        except PyiCloudMFATimeoutException:
            status_exchange.replace_status(Status.AWAITING_MFA_CODE, Status.IDLE)
            raise

        if not status_exchange.replace_status(
            Status.SUBMITTED_MFA_CODE, Status.VALIDATING_MFA_CODE
        ):
            raise PyiCloudFailedMFAException("Failed to change status")

        code = status_exchange.get_payload()
        if not code:
            raise PyiCloudFailedMFAException(
                "Internal error: did not get code for SUBMITTED_MFA_CODE status"
            )

        if not icloud.validate_2fa_code(code):
            error = "Failed to verify two-factor authentication code"
            # Notify before flipping status: set_error() below unblocks the bot to
            # retry immediately, and notify_mfa_rejected() is a blocking subprocess
            # call (up to 10s). Flipping first would let a fast retry's waiter
            # steal this stale failure notification once it finally lands.
            notify_mfa_rejected(error)
            if not status_exchange.set_error(error):
                raise PyiCloudFailedMFAException("Failed to change status of invalid code")
            # dropped back to AWAITING_MFA_TRIGGER; loop and wait for another explicit trigger
            continue

        status_exchange.replace_status(Status.VALIDATING_MFA_CODE, Status.IDLE)  # done
        notify_mfa_accepted()
        logger.info(
            "Great, you're all set up. The script can now be run without "
            "user interaction until 2FA expires.\n"
            "You can set up a notification script for when "
            "the two-factor authentication expires.\n"
            "(Use --notification-script to configure this.)"
        )
        return
