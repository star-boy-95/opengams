"""Turnkey MANAGE-WB project setup, XML settings, and workflow support for OpenGAMS.

Independent open-source tooling (not affiliated with or endorsed by the World Bank or GAMS).
"""

from __future__ import annotations

from opengams.manage.setup import (
    NATIVE_OPENGAMS_CAPABILITIES,
    PINNED_ARCHIVE_SHA256,
    PINNED_ARCHIVE_URL,
    PINNED_COMMIT,
    PINNED_COMMIT_FULL,
    PROJECT_DISCLAIMER,
    UPSTREAM_REPO,
    ProjectConfig,
    collect_manifest_files,
    compute_manifest_sha256,
    load_project,
    setup_project,
    sha256_file,
)
from opengams.manage.xml_settings import (
    ManageSettings,
    ManageXmlSchema,
    XmlControl,
    XmlTask,
    dumps_manage_toml,
    loads_manage_toml,
    normalize_step,
    parse_manage_xml,
    parse_manage_xml_text,
    read_manage_toml,
    render_from_gui_to_run,
    resolve_step_globals,
    sanitize_gams_name,
    sanitize_gams_value,
    step_gams_args,
    write_from_gui_to_run,
    write_manage_toml,
)

__all__ = [
    "NATIVE_OPENGAMS_CAPABILITIES",
    "PINNED_ARCHIVE_SHA256",
    "PINNED_ARCHIVE_URL",
    "PINNED_COMMIT",
    "PINNED_COMMIT_FULL",
    "PROJECT_DISCLAIMER",
    "UPSTREAM_REPO",
    "ManageSettings",
    "ManageXmlSchema",
    "ProjectConfig",
    "XmlControl",
    "XmlTask",
    "collect_manifest_files",
    "compute_manifest_sha256",
    "dumps_manage_toml",
    "load_project",
    "loads_manage_toml",
    "normalize_step",
    "parse_manage_xml",
    "parse_manage_xml_text",
    "read_manage_toml",
    "render_from_gui_to_run",
    "resolve_step_globals",
    "sanitize_gams_name",
    "sanitize_gams_value",
    "setup_project",
    "sha256_file",
    "step_gams_args",
    "write_from_gui_to_run",
    "write_manage_toml",
]
