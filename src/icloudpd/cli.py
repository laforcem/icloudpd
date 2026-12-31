import argparse
import copy
import datetime
import os
import pathlib
import sys
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from itertools import combinations, dropwhile
from operator import eq, not_
from typing import Any

from tzlocal import get_localzone

import foundation
from foundation.core import chain_from_iterable, compose, map_, partial_1_1, skip
from foundation.string_utils import lower
from icloudpd import deletion_sync
from icloudpd.base import (
    ensure_tzinfo,
    offset_to_datetime,
    read_delete_list,
    run_with_configs,
)
from icloudpd.config import GlobalConfig, UserConfig
from icloudpd.config_defaults import (
    BUILTIN_NOTIFICATION_FORWARDER_PATH,
    GLOBAL_OPTION_DEFAULTS,
    USER_OPTION_DEFAULTS,
)
from icloudpd.config_file import (
    ConfigFileError,
    dump_resolved_config,
    load_config_file,
    merge_user_dict,
)
from icloudpd.deletion_sync import DeletionCommand
from icloudpd.log_level import LogLevel
from icloudpd.login_confirmation import LoginConfirmation
from icloudpd.mfa_provider import MFAProvider
from icloudpd.password_provider import PasswordProvider
from icloudpd.prune import MEDIA_EXTENSIONS
from icloudpd.string_helpers import parse_timestamp_or_timedelta, splitlines
from pyicloud_ipd.file_match import FileMatchPolicy
from pyicloud_ipd.live_photo_mov_filename_policy import LivePhotoMovFilenamePolicy
from pyicloud_ipd.raw_policy import RawTreatmentPolicy
from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize


def map_align_raw_to_enum(align_raw_str: str) -> RawTreatmentPolicy:
    """Map user-friendly CLI strings to RawTreatmentPolicy enum values."""
    mapping = {
        "as-is": RawTreatmentPolicy.AS_IS,
        "original": RawTreatmentPolicy.AS_ORIGINAL,
        "alternative": RawTreatmentPolicy.AS_ALTERNATIVE,
    }
    return mapping[align_raw_str]


def non_negative_int(value: str) -> int:
    """argparse type for counts that must not be negative.

    A negative --recent crashes in islice, a negative --watch-with-interval
    busy-loops without waiting, and a negative --keep-icloud-recent-days
    deletes like 0; reject them before signing in instead.
    """
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError(f"{value} is negative")
    return result


def port_number(value: str) -> int:
    """argparse type for TCP port numbers."""
    result = int(value)
    if not 1 <= result <= 65535:
        raise argparse.ArgumentTypeError(f"{value} is not a valid port number (1-65535)")
    return result


def add_options_for_user(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    cloned = copy.deepcopy(parser)
    cloned.add_argument(
        "-d",
        "--directory",
        metavar="DIRECTORY",
        help="Local directory to use for downloads",
    )
    cloned.add_argument(
        "--auth-only",
        action="store_true",
        default=None,
        help="Create/update cookie and session tokens only.",
    )
    cloned.add_argument(
        "--adp-web-access",
        action="store_true",
        help="Request iCloud web access consent for accounts with Advanced Data Protection (ADP). "
        "Requires approving a notification on an Apple device, again each time Apple ends the approval.",
        default=None,
    )
    cloned.add_argument(
        "--cookie-directory",
        help="Directory to store cookies for authentication. Default: ~/.pyicloud",
        default=None,
    )
    cloned.add_argument(
        "--state-directory",
        help="Directory to store the asset manifest (state.db), e.g. on local disk when the library is on a network mount. Default: <directory>/.icloudpd",
        default=None,
    )
    cloned.add_argument(
        "--require-mount-marker",
        help="Skip the run and send a notification if <directory>/.mounted is missing (protects against a dropped network mount). Default: don't check",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--sync-deletions",
        help="Move photos deleted from the local library to iCloud's Recently Deleted. Requires --require-mount-marker; not compatible with --recent or --until-found. Default: don't sync deletions",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--deletion-sync-threshold",
        help="Hold deletions for review (--list-pending-deletions, --resolve-deletions) once held + new + auto-deleted in the last 7 days reaches N (N >= 1); nothing is deleted until approved. Default: -1 (no limit)",
        type=int,
        default=None,
    )
    cloned.add_argument(
        "--size",
        help="Image size to download. `medium` and `thumb` will always be added as suffixes to filenames, `adjusted` and `alternative` only if conflicting, `original` never. If `adjusted` or `alternative` is specified and missing, then `original` is used. Default: original",
        choices=["original", "medium", "thumb", "adjusted", "alternative"],
        default=None,
        action="append",
        dest="sizes",
        type=lower,
    )
    cloned.add_argument(
        "--live-photo-size",
        help="Live Photo video size to download. adjusted is the medium video of an edited Live Photo and the original video of an unedited one. Default: original",
        choices=["original", "adjusted", "medium", "thumb"],
        default=None,
        action="store",
        type=lower,
    )
    cloned.add_argument(
        "--recent",
        help="Number of recent photos to download (default: download all photos)",
        type=non_negative_int,
        default=None,
    )
    cloned.add_argument(
        "--until-found",
        help="Download the most recently added photos until we find X number of "
        "previously downloaded consecutive photos (default: download all photos)",
        type=non_negative_int,
        default=None,
    )
    cloned.add_argument(
        "-a",
        "--album",
        help="Album(s) to download, or the whole collection if not specified",
        action="append",
        default=None,
        dest="albums",
    )
    cloned.add_argument(
        "-l",
        "--list-albums",
        help="List the available albums",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--library",
        help="Library to download. Default: PrimarySync",
        default=None,
    )
    cloned.add_argument(
        "--list-libraries",
        help="List the available libraries",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--skip-videos",
        help="Don't download any videos (default: download all photos and videos)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--skip-screenshots",
        help="Don't download screenshots (default: download screenshots)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--skip-live-photos",
        help="Don't download the video part of Live Photos; the still image is still downloaded (default: download both)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--live-photo-directory",
        help="Download the video part of Live Photos to this directory instead of next to the "
        + "photo. The folder structure is applied inside it, like in --directory "
        + "(default: next to the photo)",
        default=None,
    )
    cloned.add_argument(
        "--screenshot-directory",
        help="Download screenshots to this directory instead of --directory. "
        + "The folder structure is applied inside it, like in --directory "
        + "(default: into --directory)",
        default=None,
    )
    cloned.add_argument(
        "--video-directory",
        help="Download videos (not the video part of Live Photos) to this directory instead of "
        + "--directory. The folder structure is applied inside it, like in --directory "
        + "(default: into --directory)",
        default=None,
    )
    cloned.add_argument(
        "--xmp-sidecar",
        help="Export additional data as XMP sidecar files (default: don't export)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--xmp-sidecar-only",
        help="Only write the XMP sidecar files, without downloading the photos and videos (default: download them)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--force-size",
        help="Only download the requested size (`adjusted` and `alternative` will not be forced). Default: download original if size is not available",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--auto-delete",
        help="Delete unchanged tracked files only after two complete scans without their iCloud ID "
        + "and confirmation in Recently Deleted. Filtered runs keep downloading without deletion.",
        action="store_true",
    )
    cloned.add_argument(
        "--prune-orphans",
        help="Move tracked downloads that disappeared from a shared library into .icloudpd-pruned/. "
        + "Newly written files are tracked by default; existing files require explicit adoption. "
        + "Requires a dedicated directory and a complete, nonempty library listing.",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--prune-orphans-adopt-existing",
        help="On the first successful pruning run, adopt an existing dedicated flat, original-size "
        + "shared-library mirror and quarantine unmatched media. Declares existing media managed; "
        + "preview with --dry-run first. Requires --prune-orphans and unchanged naming settings.",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--folder-structure",
        help="Folder structure. If set to `none`, all photos will be placed into the download directory. Default: {:%%Y/%%m/%%d}",
        default=None,
        type=validate_folder_structure,
    )
    cloned.add_argument(
        "--set-exif-datetime",
        help="Write the DateTimeOriginal EXIF tag from file creation date, if it doesn't exist.",
        action="store_true",
        default=None,
    )

    cloned.add_argument(
        "--notification-script",
        type=pathlib.Path,
        help="Path to external script to run when a notification event occurs "
        "(e.g. two-step authentication expiring). Invoked with a JSON payload "
        "describing the event on stdin.",
        default=None,
    )
    cloned.add_argument(
        "--notification-forwarder",
        help="Use the generic notification forwarder baked into the icloudpd "
        f"image ({BUILTIN_NOTIFICATION_FORWARDER_PATH}) instead of spelling out "
        "--notification-script. Mutually exclusive with --notification-script.",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--session-expiry-warning-days",
        type=int,
        help="Start warning this many days before the iCloud session's auth cookies expire. "
        "Set to 0 to disable the proactive warning (the reactive session_expired event, "
        "fired when a run actually hits the 2FA/2SA challenge, is unaffected). "
        "Default: 7",
        default=None,
    )
    cloned.add_argument(
        "--session-expiry-notification-interval-hours",
        type=int,
        help="Minimum hours between repeated session-expiry warnings while inside the "
        "warning window. Default: 24",
        default=None,
    )
    deprecated_kwargs: dict[str, Any] = {}
    if sys.version_info >= (3, 13):
        deprecated_kwargs["deprecated"] = True
    cloned.add_argument(
        "--delete-after-download",
        help="Delete the photo/video after downloading it."
        + ' The deleted items will appear in "Recently Deleted".'
        + " Therefore, should not be combined with --auto-delete option.",
        action="store_true",
        default=None,
        **deprecated_kwargs,
    )
    cloned.add_argument(
        "--keep-icloud-recent-days",
        help="Keep photos newer than this many days in iCloud. Delete the rest. "
        + "If set to 0, all photos will be deleted from iCloud.",
        type=non_negative_int,
        default=None,
    )
    cloned.add_argument(
        "--dry-run",
        help="Do not modify the local system or iCloud",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--keep-unicode-in-filenames",
        help="Keep Unicode characters in filenames, or remove all non-ASCII characters",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--live-photo-mov-filename-policy",
        help="How to produce filenames for the video portion of live photos: `suffix` will add _HEVC suffix and `original` will keep the filename as is. Default: suffix",
        choices=["suffix", "original"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--align-raw",
        help="For photo assets with RAW and JPEG, always treat RAW in the specified size: `original` (RAW+JPEG), `alternative` (JPEG+RAW), or unchanged (as-is). This matters when choosing sizes to download. Default: as-is",
        choices=["as-is", "original", "alternative"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--file-match-policy",
        help="Policy to identify existing files and de-duplicate. `name-size-dedup-with-suffix` appends file size to de-duplicate. `name-id7` adds asset ID from iCloud to all filenames and does not de-duplicate. Default: name-size-dedup-with-suffix",
        choices=["name-size-dedup-with-suffix", "name-id7"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--skip-created-before",
        help="Do not process assets created before the specified timestamp in ISO format (2025-01-02) or interval backwards from now (20d = 20 days ago)",
        default=None,
        type=parse_timestamp_or_timedelta_tz_error,
    )
    cloned.add_argument(
        "--skip-created-after",
        help="Do not process assets created after the specified timestamp in ISO format (2025-01-02) or interval backwards from now (20d = 20 days ago)",
        default=None,
        type=parse_timestamp_or_timedelta_tz_error,
    )
    cloned.add_argument(
        "--skip-photos",
        help="Don't download any photos (default: download all photos and videos)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--delete-list",
        help="Path to a file with assets to delete from iCloud, one `FILENAME<TAB>SIZE[<TAB>DATE]` per line. "
        "Only matching assets are deleted (they go to Recently Deleted); nothing is downloaded. "
        "Use with --dry-run first",
        default=None,
        type=pathlib.Path,
    )
    cloned.add_argument(
        "--delete-list-allow-undated",
        help="Accept lines without a DATE in --delete-list. They match by name and size alone, "
        "which can be another photo once the intended one is gone",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--delete-list-max",
        help="Refuse to run if --delete-list has more entries than this. Default: 50",
        default=None,
        type=non_negative_int,
    )
    cloned.add_argument(
        "--exclude-filename",
        help="Don't download assets whose filename matches the pattern, e.g. `IMG_12*.JPG`. "
        "Matching ignores case. Can be used several times",
        action="append",
        dest="exclude_filenames",
        default=None,
    )
    cloned.add_argument(
        "--temp-suffix",
        help="Suffix of the temporary files used while a download is in progress, "
        "must start with a dot (default: see docs)",
        type=validate_temp_suffix,
        default=None,
    )
    cloned.add_argument(
        "--ignore-indexing-state",
        help="Continue when iCloud keeps reporting the library as still indexing; the listing "
        "may then be incomplete. Can't be combined with options that delete",
        action="store_true",
        default=None,
    )
    return cloned


def add_user_option(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    cloned = copy.deepcopy(parser)
    cloned.add_argument(
        "-u",
        "--username",
        help="Apple ID email address. Starts a new configuration group.",
        type=lower,
    )
    cloned.add_argument(
        "-p",
        "--password",
        help="iCloud password for the account if `--password-provider` specifies `parameter`",
        default=None,
        type=str,
    )
    cloned.add_argument(
        "--password-file",
        help="Path to a file containing the iCloud password for the account "
        "(alternative to `--password` that keeps the value out of argv/process listing) "
        "if `--password-provider` specifies `parameter`",
        default=None,
        type=str,
    )
    return cloned


def parse_mfa_provider(provider: str) -> MFAProvider:
    provider_map = {
        "console": MFAProvider.CONSOLE,
        "webui": MFAProvider.WEBUI,
    }

    normalized_provider = lower(provider)
    if normalized_provider in provider_map:
        return provider_map[normalized_provider]
    else:
        raise ValueError(f"Only `console` and `webui` are supported, but `{provider}` was provided")


DEFAULT_CONFIG_PATH = "/etc/icloudpd/config.yaml"


def add_global_options(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    cloned = copy.deepcopy(parser)
    group = cloned.add_mutually_exclusive_group()
    group.add_argument("--help", "-h", action="store_true", help="Show this information")
    group.add_argument(
        "--version", help="Show the version, commit hash, and timestamp", action="store_true"
    )
    cloned.add_argument(
        "--resolve-deletions",
        help="Approve or reject the held deletion-sync batch for the account chosen with --for-username. Approved photos are deleted from iCloud at the end of the next sync; rejected ones re-download",
        choices=["approve", "reject"],
        default=None,
    )
    cloned.add_argument(
        "--list-pending-deletions",
        help="List the held deletion-sync batch for the account chosen with --for-username",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--for-username",
        help="Account (username) that --resolve-deletions / --list-pending-deletions act on",
        default=None,
    )
    cloned.add_argument(
        "--for-library",
        help="Library of that account for --resolve-deletions / --list-pending-deletions. Default: PrimarySync",
        default=None,
    )
    cloned.add_argument(
        "--use-os-locale",
        help="Use the locale of the host OS to format dates",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--only-print-filenames",
        help="Only print the filenames of all files that will be downloaded "
        "(not including files that are already downloaded). "
        + "(Does not download or delete any files.)",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--log-level",
        help="Log level. Default: debug",
        choices=["debug", "info", "error"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--no-progress-bar",
        help="Disable the one-line progress bar and print log messages on separate lines "
        "(progress bar is disabled by default if there is no TTY attached)",
        action="store_true",
        default=None,
    )
    deprecated_kwargs: dict[str, Any] = {}
    if sys.version_info >= (3, 13):
        deprecated_kwargs["deprecated"] = True
    cloned.add_argument(
        "--threads-num",
        help="Number of CPU threads - deprecated & always 1. To be removed in a future version",
        type=int,
        default=None,
        **deprecated_kwargs,
    )
    cloned.add_argument(
        "--domain",
        help="Which iCloud root domain to use. Use 'cn' for mainland China. Default: com",
        choices=["com", "cn"],
        default=None,
    )
    cloned.add_argument(
        "--watch-with-interval",
        help="Run downloading in an infinite cycle, waiting the specified seconds between runs",
        type=non_negative_int,
        default=None,
    )
    cloned.add_argument(
        "--webui-api",
        help="Serve the read-only status API (/api/status and /api/activity) from the WebUI server, for other "
        "programs to follow what icloudpd does. Off by default. Only available while the WebUI server runs, "
        "for example with --mfa-provider webui",
        action="store_true",
        default=None,
    )
    cloned.add_argument(
        "--password-provider",
        dest="password_providers",
        help="Specify password providers to check in the given order. Default: [`parameter`, `keyring`, `console`]",
        choices=["console", "keyring", "parameter", "webui"],
        default=None,
        action="append",
        type=lower,
    )
    cloned.add_argument(
        "--mfa-provider",
        help="Specify where to get the MFA code from",
        choices=["console", "webui"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--webui-port",
        help="Port for the WebUI server (used for `webui` password/MFA providers). Default: 2011",
        type=int,
        default=None,
    )
    cloned.add_argument(
        "--control-token-file",
        help="File holding the bearer token for the deletion-review control channel. "
        "The channel is off unless this is set.",
        type=str,
        default=None,
    )
    cloned.add_argument(
        "--control-port",
        help="Port for the deletion-review control channel. Default: 2012",
        type=int,
        default=None,
    )
    cloned.add_argument(
        "--config",
        dest="config_path",
        help=f"Path to a YAML config file. Default: use {DEFAULT_CONFIG_PATH} if it exists, "
        "otherwise pure CLI arguments.",
        default=None,
        type=str,
    )
    cloned.add_argument(
        "--print-config",
        help="Print the fully resolved configuration (CLI args + config file + "
        "built-in defaults, merged) as YAML, then exit.",
        action="store_true",
        default=False,
    )
    cloned.add_argument(
        "--login-confirmation",
        help="Ask for confirmation before signing in to iCloud when the session is missing or expired. "
        "`webui` waits for the Start button in the WebUI. Default: see docs",
        choices=["none", "webui"],
        default=None,
        type=lower,
    )
    cloned.add_argument(
        "--mfa-no-auto-push",
        help="With --mfa-provider console, do not send the sign-in prompt to your Apple devices "
        "before asking for the code, so the code can be sent by SMS without a prompt appearing",
        default=None,
        action="store_true",
    )
    cloned.add_argument(
        "--webui-host",
        help="Address the WebUI server listens on. Use 127.0.0.1 to allow access from this computer only. Default: see docs",
        default=None,
    )
    cloned.add_argument(
        "--webui-url",
        help="Address where you open the WebUI, for example http://nas.local:8080. It is added as a link to the notification email. Default: no link",
        default=None,
    )
    return cloned


def log_level(inp: str) -> LogLevel:
    if inp == "debug":
        return LogLevel.DEBUG
    elif inp == "info":
        return LogLevel.INFO
    elif inp == "error":
        return LogLevel.ERROR
    else:
        raise argparse.ArgumentTypeError(f"Unsupported log level {inp}")


def parse_timestamp_or_timedelta_tz_error(
    formatted: str | None,
) -> datetime.datetime | datetime.timedelta | None:
    """Convert ISO dates to datetime with tz and interval in days to time interval. Raise exception in case of error."""
    if formatted is None:
        return None
    result = parse_timestamp_or_timedelta(formatted)
    if result is None:
        raise argparse.ArgumentTypeError("Not an ISO timestamp or time interval in days")
    if isinstance(result, datetime.datetime):
        return ensure_tzinfo(get_localzone(), result)
    return result


def format_help_for_parser_(parser: argparse.ArgumentParser) -> str:
    return parser.format_help()


def format_help() -> str:
    # create fake parser and return it's help
    pre_options_predicate: Callable[[str], bool] = compose(not_, partial_1_1(eq, "options:"))
    skip_to_options_header: Callable[[Iterable[str]], Iterable[str]] = partial_1_1(
        dropwhile, pre_options_predicate
    )
    skip_to_options = compose(partial_1_1(skip, 1), skip_to_options_header)

    help_in_lines = compose(splitlines, format_help_for_parser_)

    extract_option_lines = compose(skip_to_options, help_in_lines)

    # without colors: from Python 3.14 argparse colors the help in a terminal, and the
    # "options:" header the lines are cut at would not match (#1474)
    no_color: dict[str, Any] = {"color": False} if sys.version_info >= (3, 14) else {}
    dummy_parser = argparse.ArgumentParser(
        exit_on_error=False, add_help=False, allow_abbrev=False, **no_color
    )

    global_help = compose(extract_option_lines, add_global_options)(dummy_parser)

    default_help = compose(extract_option_lines, add_options_for_user)(dummy_parser)

    user_help = compose(extract_option_lines, add_user_option)(dummy_parser)

    all_help = chain_from_iterable(
        [
            ["usage: icloudpd [GLOBAL] [COMMON] [<USER> [COMMON] <USER> [COMMON] ...]", ""],
            ["GLOBAL options. Applied for all user settings."],
            global_help,
            [
                "",
                "COMMON options. If specified before the first username, then used as defaults for settings for all users.",
            ],
            default_help,
            ["", "USER options. Can be specified for setting user configuration only."],
            user_help,
        ]
    )

    return "\n".join(all_help)


def _resolve_notification_script(user_ns: argparse.Namespace, get: Callable[[str], Any]) -> Any:
    notification_script = get("notification_script")
    notification_forwarder = get("notification_forwarder")
    if notification_forwarder and notification_script:
        raise ConfigFileError(
            f"user {getattr(user_ns, 'username', None)!r}: --notification-forwarder/"
            "notification_forwarder and --notification-script/notification_script "
            "are mutually exclusive — pick one."
        )
    if notification_forwarder:
        return pathlib.Path(BUILTIN_NOTIFICATION_FORWARDER_PATH)
    return notification_script


def map_to_config(user_ns: argparse.Namespace) -> UserConfig:
    def get(field: str) -> Any:
        value = getattr(user_ns, field, None)
        return value if value is not None else USER_OPTION_DEFAULTS[field]

    return UserConfig(
        username=user_ns.username,
        password=getattr(user_ns, "password", None),
        password_file=getattr(user_ns, "password_file", None),
        directory=get("directory"),
        auth_only=get("auth_only"),
        adp_web_access=get("adp_web_access"),
        cookie_directory=get("cookie_directory"),
        state_directory=get("state_directory"),
        require_mount_marker=get("require_mount_marker"),
        sync_deletions=get("sync_deletions"),
        deletion_sync_threshold=get("deletion_sync_threshold"),
        sizes=list(map_(AssetVersionSize, foundation.unique_sequence(get("sizes")))),
        live_photo_size=LivePhotoVersionSize[get("live_photo_size").upper()],
        recent=get("recent"),
        until_found=get("until_found"),
        albums=get("albums"),
        list_albums=get("list_albums"),
        library=get("library"),
        list_libraries=get("list_libraries"),
        skip_videos=get("skip_videos"),
        skip_live_photos=get("skip_live_photos"),
        xmp_sidecar=get("xmp_sidecar") or get("xmp_sidecar_only"),
        force_size=get("force_size"),
        auto_delete=get("auto_delete"),
        folder_structure=get("folder_structure"),
        set_exif_datetime=get("set_exif_datetime"),
        notification_script=_resolve_notification_script(user_ns, get),
        session_expiry_warning_days=get("session_expiry_warning_days"),
        session_expiry_notification_interval_hours=get(
            "session_expiry_notification_interval_hours"
        ),
        delete_after_download=get("delete_after_download"),
        keep_icloud_recent_days=get("keep_icloud_recent_days"),
        dry_run=get("dry_run"),
        keep_unicode_in_filenames=get("keep_unicode_in_filenames"),
        live_photo_mov_filename_policy=LivePhotoMovFilenamePolicy(
            get("live_photo_mov_filename_policy")
        ),
        align_raw=map_align_raw_to_enum(get("align_raw")),
        file_match_policy=FileMatchPolicy(get("file_match_policy")),
        skip_created_before=get("skip_created_before"),
        skip_created_after=get("skip_created_after"),
        skip_photos=get("skip_photos"),
        prune_orphans=get("prune_orphans"),
        prune_orphans_adopt_existing=get("prune_orphans_adopt_existing"),
        live_photo_directory=get("live_photo_directory"),
        screenshot_directory=get("screenshot_directory"),
        video_directory=get("video_directory"),
        delete_list=pathlib.Path(get("delete_list")) if get("delete_list") else None,
        delete_list_max=get("delete_list_max"),
        delete_list_allow_undated=get("delete_list_allow_undated"),
        skip_screenshots=get("skip_screenshots"),
        exclude_filenames=tuple(get("exclude_filenames") or ()),
        temp_suffix=validate_temp_suffix(get("temp_suffix")),
        xmp_sidecar_only=get("xmp_sidecar_only"),
        ignore_indexing_state=get("ignore_indexing_state"),
    )


def map_to_global_config(global_ns: argparse.Namespace) -> GlobalConfig:
    def get(field: str) -> Any:
        value = getattr(global_ns, field, None)
        return value if value is not None else GLOBAL_OPTION_DEFAULTS[field]

    resolve = getattr(global_ns, "resolve_deletions", None)
    list_pending = bool(getattr(global_ns, "list_pending_deletions", None))
    for_username = getattr(global_ns, "for_username", None)
    deletion_command: DeletionCommand | None = None
    if resolve or list_pending:
        if resolve and list_pending:
            raise argparse.ArgumentError(
                None, "--resolve-deletions and --list-pending-deletions cannot be combined"
            )
        if not for_username:
            raise argparse.ArgumentError(
                None, "--resolve-deletions and --list-pending-deletions require --for-username"
            )
        deletion_command = DeletionCommand(
            action=resolve or "list",
            username=for_username,
            library=getattr(global_ns, "for_library", None) or "PrimarySync",
        )
    return GlobalConfig(
        deletion_command=deletion_command,
        help=global_ns.help,
        version=global_ns.version,
        use_os_locale=get("use_os_locale"),
        only_print_filenames=get("only_print_filenames"),
        log_level=log_level(get("log_level")),
        no_progress_bar=get("no_progress_bar"),
        threads_num=get("threads_num"),
        domain=get("domain"),
        watch_with_interval=get("watch_with_interval"),
        password_providers=list(
            map_(PasswordProvider, foundation.unique_sequence(get("password_providers")))
        ),
        mfa_provider=MFAProvider(get("mfa_provider")),
        webui_port=get("webui_port"),
        control_token_file=get("control_token_file"),
        control_port=get("control_port"),
        webui_api=get("webui_api"),
        mfa_auto_push=False
        if getattr(global_ns, "mfa_no_auto_push", None)
        else get("mfa_auto_push"),
        webui_host=get("webui_host"),
        webui_url=get("webui_url"),
        login_confirmation=LoginConfirmation(get("login_confirmation")),
    )


def starts_user_config(arg: str) -> bool:
    """-u or --username, also with the value attached (--username=u1, -uu1)

    An argument with a space is a value, e.g. --smtp-password "-u pass"
    """
    return arg == "--username" or (arg.startswith(("--username=", "-u")) and " " not in arg)


def parse(args: Sequence[str]) -> tuple[GlobalConfig, Sequence[UserConfig]]:
    # default --help, unless a config file will be found at the default path
    if len(args) == 0 and not os.path.isfile(DEFAULT_CONFIG_PATH):
        args = ["--help"]
    else:
        pass

    # Extract global options first from anywhere in the args using parse_known_args
    global_parser: argparse.ArgumentParser = add_global_options(
        argparse.ArgumentParser(exit_on_error=False, add_help=False, allow_abbrev=False)
    )
    global_ns, non_global_args = global_parser.parse_known_args(args)

    config_path = global_ns.config_path or (
        DEFAULT_CONFIG_PATH if os.path.isfile(DEFAULT_CONFIG_PATH) else None
    )

    # Now split the remaining non-global args by username boundaries
    splitted_args = foundation.split_with_alternatives(
        list(filter(starts_user_config, non_global_args)), non_global_args
    )
    default_args = splitted_args[0]
    cli_specifies_users = len(splitted_args) > 1

    default_parser: argparse.ArgumentParser = add_options_for_user(
        argparse.ArgumentParser(exit_on_error=False, add_help=False, allow_abbrev=False)
    )

    default_ns = default_parser.parse_args(default_args)

    if config_path is not None:
        if cli_specifies_users:
            raise argparse.ArgumentError(
                None,
                "--config (or a config file found at the default path) cannot be combined "
                "with -u/--username CLI arguments — define accounts in the config file's "
                "`users:` list instead.",
            )
        raw_config = load_config_file(config_path)

        # CLI values given alongside --config act as a uniform override for every account,
        # since there's no per-account CLI targeting available in config-file mode.
        global_overrides = {
            field: getattr(global_ns, field, None) for field in GLOBAL_OPTION_DEFAULTS
        }
        merged_global_raw = {
            field: (
                global_overrides[field]
                if global_overrides[field] is not None
                else raw_config.app.get(field)
            )
            for field in GLOBAL_OPTION_DEFAULTS
        }
        for field, value in merged_global_raw.items():
            setattr(global_ns, field, value)

        cli_user_overrides = {
            field: getattr(default_ns, field, None) for field in USER_OPTION_DEFAULTS
        }

        user_nses = []
        for user_entry in raw_config.users:
            merged_user_dict = merge_user_dict(raw_config.all_users, user_entry)
            user_ns = argparse.Namespace()
            user_ns.username = merged_user_dict["username"]
            user_ns.password = None
            user_ns.password_file = merged_user_dict.get("password_file")
            for field in USER_OPTION_DEFAULTS:
                cli_value = cli_user_overrides[field]
                file_value = merged_user_dict.get(field)
                setattr(user_ns, field, cli_value if cli_value is not None else file_value)
            user_nses.append(map_to_config(user_ns))

        return (map_to_global_config(global_ns), user_nses)

    user_parser: argparse.ArgumentParser = add_user_option(
        add_options_for_user(
            argparse.ArgumentParser(exit_on_error=False, add_help=False, allow_abbrev=False)
        )
    )
    user_nses = [
        map_to_config(user_parser.parse_args(user_args, copy.deepcopy(default_ns)))
        for user_args in splitted_args[1:]
    ]

    return (map_to_global_config(global_ns), user_nses)


def _resolved_config_as_dicts(
    global_config: GlobalConfig, user_configs: Sequence[UserConfig]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    app: dict[str, Any] = {
        "log_level": global_config.log_level.value,
        "mfa_provider": global_config.mfa_provider.value,
        "watch_with_interval": global_config.watch_with_interval,
        "domain": global_config.domain,
        "webui_port": global_config.webui_port,
        "control_token_file": global_config.control_token_file,
        "control_port": global_config.control_port,
        "no_progress_bar": global_config.no_progress_bar,
        "only_print_filenames": global_config.only_print_filenames,
        "use_os_locale": global_config.use_os_locale,
        "threads_num": global_config.threads_num,
        "password_providers": [p.value for p in global_config.password_providers],
    }
    users: list[dict[str, Any]] = []
    for user_config in user_configs:
        users.append(
            {
                "username": user_config.username,
                "directory": user_config.directory,
                "sizes": [s.value for s in user_config.sizes],
                "skip_videos": user_config.skip_videos,
                "skip_photos": user_config.skip_photos,
                "skip_live_photos": user_config.skip_live_photos,
                "folder_structure": user_config.folder_structure,
                "dry_run": user_config.dry_run,
                "password_file": user_config.password_file,
            }
        )
    return app, users


def delete_list_error(global_ns: GlobalConfig, user_nses: Sequence[UserConfig]) -> str | None:
    """Everything that can be checked about --delete-list without signing in to iCloud."""
    for user_ns in user_nses:
        if user_ns.delete_list is None:
            continue
        if global_ns.watch_with_interval:
            return "--delete-list cannot be used with --watch-with-interval (the list would run again every interval)"
        ignored = [
            flag
            for flag, used in (
                ("--album", bool(user_ns.albums)),
                ("--recent", user_ns.recent is not None),
                ("--until-found", user_ns.until_found is not None),
                ("--skip-videos", user_ns.skip_videos),
                ("--skip-photos", user_ns.skip_photos),
                ("--skip-live-photos", user_ns.skip_live_photos),
                ("--auto-delete", user_ns.auto_delete),
                ("--delete-after-download", user_ns.delete_after_download),
                ("--keep-icloud-recent-days", user_ns.keep_icloud_recent_days is not None),
                ("--skip-created-before", user_ns.skip_created_before is not None),
                ("--skip-created-after", user_ns.skip_created_after is not None),
                ("--skip-screenshots", user_ns.skip_screenshots),
                ("--exclude-filename", bool(user_ns.exclude_filenames)),
                ("--live-photo-directory", bool(user_ns.live_photo_directory)),
                ("--screenshot-directory", bool(user_ns.screenshot_directory)),
                ("--video-directory", bool(user_ns.video_directory)),
                ("--xmp-sidecar-only", user_ns.xmp_sidecar_only),
                ("--ignore-indexing-state", user_ns.ignore_indexing_state),
                ("--prune-orphans", user_ns.prune_orphans),
                ("--only-print-filenames", global_ns.only_print_filenames),
                ("--list-albums", user_ns.list_albums),
                ("--list-libraries", user_ns.list_libraries),
                ("--auth-only", user_ns.auth_only),
            )
            if used
        ]
        if ignored:
            return (
                f"--delete-list deletes from the whole library and downloads nothing, "
                f"so it cannot be combined with {', '.join(ignored)}"
            )
        try:
            entries = read_delete_list(str(user_ns.delete_list), user_ns.delete_list_allow_undated)
        except (OSError, ValueError) as error:
            return f"Cannot use --delete-list: {error}"
        if len(entries) > user_ns.delete_list_max:
            return (
                f"Delete list has {len(entries)} entries, more than --delete-list-max "
                f"{user_ns.delete_list_max}"
            )
    return None


def _destination_key(path: pathlib.Path) -> tuple[int, int, tuple[str, ...]]:
    # Use physical identity where possible (including case aliases and bind mounts).
    # For missing components we cannot establish case sensitivity before download.
    missing: list[str] = []
    while True:
        try:
            info = path.stat()
            return info.st_dev, info.st_ino, tuple(reversed(missing))
        except FileNotFoundError:
            if path == path.parent:
                raise
            missing.append(unicodedata.normalize("NFC", path.name).casefold())
            path = path.parent


def auto_delete_destination_error(configs: Sequence[UserConfig]) -> str | None:
    if len(configs) < 2 or not any(config.auto_delete for config in configs):
        return None
    try:
        destinations = [
            {
                resolved
                for path in (
                    config.directory,
                    config.live_photo_directory,
                    config.screenshot_directory,
                    config.video_directory,
                )
                if path
                # Downloads normalize ".." before walking the filesystem. State and
                # locks also resolve the supplied path, so account for both trees.
                for resolved in (
                    pathlib.Path(os.path.normpath(path)).resolve(),
                    pathlib.Path(path).resolve(),
                )
            }
            for config in configs
        ]
        for left, right in combinations(destinations, 2):
            for roots, others in ((left, right), (right, left)):
                keys = {_destination_key(path) for path in roots}
                for path in others:
                    if any(_destination_key(parent) in keys for parent in (path, *path.parents)):
                        return f"--auto-delete requires non-overlapping destinations across users: {path}"
    except (OSError, RuntimeError) as error:
        return f"--auto-delete cannot verify destination directories: {error}"
    return None


def cli() -> int:
    try:
        global_ns, user_nses = parse(sys.argv[1:])
    except (argparse.ArgumentError, ConfigFileError) as error:
        print(error)
        return 2
    if "--print-config" in sys.argv:
        app, users = _resolved_config_as_dicts(global_ns, user_nses)
        print(dump_resolved_config(app, users), end="")
        return 0
    if global_ns.use_os_locale:
        from locale import LC_ALL, Error, setlocale

        try:
            setlocale(LC_ALL, "")
        except Error as error:
            # e.g. LANG/LC_ALL names a locale that isn't installed (common in containers)
            print(
                f"Cannot use the system locale ({error}), using the default locale",
                file=sys.stderr,
            )
    else:
        pass
    if global_ns.help:
        print(format_help())
        return 0
    elif global_ns.version:
        print(foundation.version_info_formatted())
        return 0
    elif global_ns.deletion_command is not None:
        return deletion_sync.run_command(global_ns.deletion_command, user_nses)
    else:
        # check param compatibility
        if [user_ns for user_ns in user_nses if user_ns.skip_videos and user_ns.skip_photos]:
            print(
                "Only one of --skip-videos and --skip-photos can be used at a time for each configuration"
            )
            return 2

        elif (delete_list_message := delete_list_error(global_ns, user_nses)) is not None:
            print(delete_list_message)
            return 2

        elif not global_ns.mfa_auto_push and global_ns.mfa_provider == MFAProvider.WEBUI:
            print(
                "--mfa-no-auto-push cannot be combined with --mfa-provider webui, "
                "which always sends the prompt to your devices"
            )
            return 2

        # check required directory param only if not list albums
        elif [
            user_ns
            for user_ns in user_nses
            if not user_ns.list_albums
            and not user_ns.list_libraries
            and not user_ns.directory
            and not user_ns.auth_only
            and user_ns.delete_list is None
        ]:
            print(
                "--auth-only, --directory, --list-libraries, or --list-albums are required for each configuration"
            )
            return 2

        elif any(
            user_ns.ignore_indexing_state
            and (
                user_ns.auto_delete
                or user_ns.delete_after_download
                or user_ns.keep_icloud_recent_days is not None
            )
            for user_ns in user_nses
        ):
            # a listing that is really incomplete must never lead to deletions (#1387)
            print(
                "--ignore-indexing-state cannot be combined with --auto-delete, "
                "--delete-after-download or --keep-icloud-recent-days"
            )
            return 2

        elif any(
            user_ns.live_photo_directory and (user_ns.skip_live_photos or user_ns.prune_orphans)
            for user_ns in user_nses
        ):
            print(
                "--live-photo-directory can't be combined with --skip-live-photos or "
                "--prune-orphans"
            )
            return 2

        elif any(
            user_ns.screenshot_directory and (user_ns.skip_screenshots or user_ns.prune_orphans)
            for user_ns in user_nses
        ):
            print(
                "--screenshot-directory can't be combined with --skip-screenshots or "
                "--prune-orphans"
            )
            return 2

        elif any(
            user_ns.video_directory and (user_ns.skip_videos or user_ns.prune_orphans)
            for user_ns in user_nses
        ):
            print("--video-directory can't be combined with --skip-videos or --prune-orphans")
            return 2

        elif any(
            user_ns.prune_orphans_adopt_existing
            and (
                not user_ns.prune_orphans
                or user_ns.folder_structure.lower() != "none"
                or set(user_ns.sizes) != {AssetVersionSize.ORIGINAL}
                or user_ns.live_photo_size != LivePhotoVersionSize.ORIGINAL
                or user_ns.skip_live_photos
                or user_ns.align_raw != RawTreatmentPolicy.AS_IS
                or user_ns.file_match_policy != FileMatchPolicy.NAME_SIZE_DEDUP_WITH_SUFFIX
                or user_ns.live_photo_mov_filename_policy != LivePhotoMovFilenamePolicy.SUFFIX
            )
            for user_ns in user_nses
        ):
            print(
                "--prune-orphans-adopt-existing requires --prune-orphans, --folder-structure none, "
                "original photo/video sizes, live photos enabled, --align-raw as-is, "
                "--file-match-policy name-size-dedup-with-suffix and "
                "--live-photo-mov-filename-policy suffix"
            )
            return 2

        elif any(
            user_ns.prune_orphans
            and (
                user_ns.library == "PrimarySync"
                or user_ns.delete_after_download
                or user_ns.keep_icloud_recent_days is not None
                or global_ns.only_print_filenames
            )
            for user_ns in user_nses
        ):
            print(
                "--prune-orphans requires --library and cannot be combined with "
                "--delete-after-download, --keep-icloud-recent-days or --only-print-filenames"
            )
            return 2

        elif any(
            user_ns.xmp_sidecar_only
            and (
                user_ns.prune_orphans
                or user_ns.delete_after_download
                or user_ns.keep_icloud_recent_days is not None
                or user_ns.until_found is not None
                or global_ns.only_print_filenames
            )
            for user_ns in user_nses
        ):
            # without the media files nothing is kept locally, so nothing may be deleted from iCloud
            print(
                "--xmp-sidecar-only cannot be combined with --prune-orphans, --delete-after-download, "
                "--keep-icloud-recent-days, --until-found or --only-print-filenames"
            )
            return 2

        elif (destination_error := auto_delete_destination_error(user_nses)) is not None:
            print(destination_error)
            return 2

        elif any(
            first.prune_orphans
            and first.directory
            and second.directory
            and (
                pathlib.Path(first.directory)
                .resolve()
                .is_relative_to(pathlib.Path(second.directory).resolve())
                or pathlib.Path(second.directory)
                .resolve()
                .is_relative_to(pathlib.Path(first.directory).resolve())
            )
            for first in user_nses
            for second in user_nses
            if first is not second
        ):
            print("--prune-orphans requires a dedicated, non-overlapping download directory")
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.auto_delete and user_ns.delete_after_download
        ]:
            print(
                "--auto-delete and --delete-after-download are mutually exclusive per configuration"
            )
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.keep_icloud_recent_days is not None and user_ns.delete_after_download
        ]:
            print(
                "--keep-icloud-recent-days and --delete-after-download should not be used together in one configuration"
            )
            return 2

        elif [
            (user_ns, flag)
            for user_ns in user_nses
            if user_ns.sync_deletions
            for flag, value in (
                ("--recent", user_ns.recent),
                ("--until-found", user_ns.until_found),
            )
            if value is not None
        ]:
            print("--sync-deletions is not compatible with --recent or --until-found")
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.sync_deletions and not user_ns.require_mount_marker
        ]:
            print(
                "--sync-deletions requires --require-mount-marker (require_mount_marker) so a dropped mount is never mistaken for mass deletion"
            )
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.deletion_sync_threshold is not None
            and (user_ns.deletion_sync_threshold == 0 or user_ns.deletion_sync_threshold < -1)
        ]:
            print("--deletion-sync-threshold must be -1 (no limit) or at least 1")
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.keep_icloud_recent_days is not None and user_ns.auto_delete
        ]:
            # assets --keep-icloud-recent-days moves to Recently Deleted would be deleted locally too
            print(
                "--keep-icloud-recent-days and --auto-delete should not be used together in one configuration"
            )
            return 2

        elif [
            user_ns
            for user_ns in user_nses
            if user_ns.skip_created_before is not None
            and user_ns.skip_created_after is not None
            and offset_to_datetime(user_ns.skip_created_before)
            > offset_to_datetime(user_ns.skip_created_after)
        ]:
            print(
                "--skip-created-before must be earlier than --skip-created-after, otherwise no assets can match"
            )
            return 2

        elif global_ns.watch_with_interval and (
            [
                user_ns
                for user_ns in user_nses
                if user_ns.list_albums or user_ns.auth_only or user_ns.list_libraries
            ]
            or global_ns.only_print_filenames
        ):
            print(
                "--watch-with-interval is not compatible with --list-albums, --list-libraries, --only-print-filenames, and --auth-only"
            )
            return 2
        else:
            try:
                return run_with_configs(global_ns, user_nses)
            except ConfigFileError as error:
                print(error)
                return 2


def validate_temp_suffix(suffix: str) -> str:
    if not suffix or "/" in suffix or "\\" in suffix:
        raise argparse.ArgumentTypeError(
            f"Suffix {suffix!r} specified in --temp-suffix must not be empty or contain a path separator"
        )
    # Without a leading dot the suffix glues onto the extension ("jpg" makes "x.jpg"
    # end in "jpg"), so --prune-orphans would take every photo for a temporary file
    if not suffix.startswith("."):
        raise argparse.ArgumentTypeError(
            f"Suffix {suffix!r} specified in --temp-suffix must start with a dot, e.g. .{suffix}"
        )
    # A leftover temporary file must not look like media or a sidecar, or indexers and
    # --prune-orphans-adopt-existing would treat it as one
    extension = pathlib.PurePath("x" + suffix).suffix.lower()
    if extension in MEDIA_EXTENSIONS or extension == ".xmp":
        raise argparse.ArgumentTypeError(
            f"Suffix {suffix!r} specified in --temp-suffix must not end with a media or sidecar extension"
        )
    return suffix


def validate_folder_structure(folder_structure: str) -> str:
    if lower(folder_structure) == "none":
        return "none"
    else:
        try:
            folder_structure.format(datetime.datetime.now())
            return folder_structure
        except:  # noqa E722
            raise argparse.ArgumentTypeError(
                f"Format {folder_structure} specified in --folder-structure is incorrect"
            ) from None
