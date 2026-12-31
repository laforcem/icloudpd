import datetime
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass

from icloudpd.deletion_sync import DeletionCommand
from icloudpd.log_level import LogLevel
from icloudpd.login_confirmation import LoginConfirmation
from icloudpd.mfa_provider import MFAProvider
from icloudpd.password_provider import PasswordProvider
from pyicloud_ipd.file_match import FileMatchPolicy
from pyicloud_ipd.live_photo_mov_filename_policy import LivePhotoMovFilenamePolicy
from pyicloud_ipd.raw_policy import RawTreatmentPolicy
from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize


@dataclass(kw_only=True)
class _DefaultConfig:
    directory: str
    auth_only: bool
    adp_web_access: bool = False
    cookie_directory: str
    state_directory: str | None
    require_mount_marker: bool
    sync_deletions: bool
    deletion_sync_threshold: int
    sizes: Sequence[AssetVersionSize]
    live_photo_size: LivePhotoVersionSize
    recent: int | None
    until_found: int | None
    albums: Sequence[str]
    list_albums: bool
    library: str
    list_libraries: bool
    skip_videos: bool
    skip_live_photos: bool
    xmp_sidecar: bool
    force_size: bool
    auto_delete: bool
    prune_orphans: bool = False
    live_photo_directory: str | None = None
    screenshot_directory: str | None = None
    video_directory: str | None = None
    prune_orphans_adopt_existing: bool = False
    folder_structure: str
    set_exif_datetime: bool
    notification_script: pathlib.Path | None
    session_expiry_warning_days: int = 7
    session_expiry_notification_interval_hours: int = 24
    delete_after_download: bool
    keep_icloud_recent_days: int | None
    dry_run: bool
    keep_unicode_in_filenames: bool
    live_photo_mov_filename_policy: LivePhotoMovFilenamePolicy
    align_raw: RawTreatmentPolicy
    file_match_policy: FileMatchPolicy
    skip_created_before: datetime.datetime | datetime.timedelta | None
    skip_created_after: datetime.datetime | datetime.timedelta | None
    skip_photos: bool
    delete_list: pathlib.Path | None = None
    delete_list_max: int = 50
    delete_list_allow_undated: bool = False
    skip_screenshots: bool = False
    exclude_filenames: Sequence[str] = ()
    temp_suffix: str = ".part"
    xmp_sidecar_only: bool = False
    ignore_indexing_state: bool = False


@dataclass(kw_only=True)
class UserConfig(_DefaultConfig):
    username: str
    password: str | None
    password_file: str | None


@dataclass(kw_only=True)
class GlobalConfig:
    help: bool
    version: bool
    use_os_locale: bool
    only_print_filenames: bool
    log_level: LogLevel
    no_progress_bar: bool
    threads_num: int
    domain: str
    watch_with_interval: int | None
    password_providers: Sequence[PasswordProvider]
    mfa_provider: MFAProvider
    webui_port: int
    control_token_file: str | None
    control_port: int
    deletion_command: DeletionCommand | None = None
    mfa_auto_push: bool = True
    webui_host: str = "0.0.0.0"
    webui_api: bool = False
    webui_url: str | None = None
    login_confirmation: LoginConfirmation = LoginConfirmation.NONE
