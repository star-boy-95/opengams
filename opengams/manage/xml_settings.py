"""MANAGE-WB XML settings parser, ``manage.toml`` config I/O, and ``fromGuiToRun.gms`` generator.

Independent open-source implementation using only the Python standard library.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Sequence

from opengams.errors import OpenGAMSError

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - exercised directly via _parse_simple_toml tests
    tomllib = None  # type: ignore[assignment]

MAX_XML_BYTES = 10 * 1024 * 1024  # 10 MiB safety limit

_GAMS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_VALUE_CHARS = frozenset('$%"\';`|&<>\\')
_FORBIDDEN_LINE_SEPS = frozenset("\r\n\x0b\x0c\x85\u2028\u2029")
_FORBIDDEN_SEQUENCES = ("/*", "*/", "!!")
_DOCTYPE_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_TASK_TAGS = frozenset({"task", "tab", "page", "step", "run"})
_CONTROL_TAGS = frozenset(
    {
        "control",
        "parameter",
        "param",
        "option",
        "field",
        "setting",
        "combobox",
        "checkbox",
        "textfield",
        "filechooser",
        "filebrowser",
        "file",
        "radiobutton",
        "spinner",
        "input",
        "select",
        "dropdown",
        "global",
        "setglobal",
        "variable",
    }
)
_CHOICE_TAGS = frozenset({"item", "choice", "option", "entry", "value"})

_STEP_ALIASES: dict[str, str] = {
    "data": "data",
    "prepare gtap sam": "data",
    "prepare_gtap_sam": "data",
    "prepare-gtap-sam": "data",
    "gtapsam": "data",
    "sam": "data",
    "baseline": "baseline",
    "bau": "baseline",
    "base": "baseline",
    "scenario": "scenario",
    "simulation": "scenario",
    "sim": "scenario",
    "shock": "scenario",
}

_CANONICAL_TASK_NAMES: dict[str, str] = {
    "data": "Prepare GTAP SAM",
    "baseline": "Baseline",
    "scenario": "Simulation",
}

_DEFAULT_GMS_FILES: dict[str, str] = {
    "data": "gtapSamV6.gms",
    "baseline": "run.gms",
    "scenario": "run.gms",
}


def _strip_ns(tag: str) -> str:
    """Strip any XML namespace prefix from an ElementTree tag."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _attr_ci(elem: ET.Element, *names: str) -> Optional[str]:
    """Case-insensitive attribute lookup on an XML element."""
    lowered = {k.lower(): v for k, v in elem.attrib.items()}
    for name in names:
        val = lowered.get(name.lower())
        if val is not None:
            return val
    return None


def _child_text_ci(elem: ET.Element, *names: str) -> Optional[str]:
    """Case-insensitive direct child text lookup on an XML element."""
    wanted = {n.lower() for n in names}
    for child in elem:
        if _strip_ns(child.tag).lower() in wanted and child.text is not None:
            text = child.text.strip()
            if text:
                return text
    return None


def _slug_step(task_name: str) -> str:
    """Map a MANAGE-WB task name to a canonical step key."""
    key = re.sub(r"\s+", " ", task_name.strip()).lower()
    if key in _STEP_ALIASES:
        return _STEP_ALIASES[key]
    return re.sub(r"[^a-z0-9]+", "_", key).strip("_") or "task"


def normalize_step(step: str) -> str:
    """Normalize a step or MANAGE-WB task name to ``data``, ``baseline``, or ``scenario``."""
    if not isinstance(step, str) or not step.strip():
        raise OpenGAMSError("Step name must be a non-empty string")
    key = re.sub(r"\s+", " ", step.strip()).lower()
    if key in _STEP_ALIASES:
        return _STEP_ALIASES[key]
    raise OpenGAMSError(
        f"Unknown MANAGE-WB step {step!r}; expected one of 'data', 'baseline', 'scenario' "
        "(or task names 'Prepare GTAP SAM', 'Baseline', 'Simulation')"
    )


def sanitize_gams_name(name: str) -> str:
    """Validate a GAMS compile-time global variable identifier."""
    if not isinstance(name, str) or not _GAMS_NAME_RE.match(name):
        raise OpenGAMSError(
            f"Invalid GAMS global variable name {name!r}: must match [A-Za-z_][A-Za-z0-9_]{{0,63}}"
        )
    return name


def sanitize_gams_value(
    value: Any,
    *,
    field_name: str = "value",
    is_path: bool = False,
    allow_absolute: bool = True,
) -> str:
    """Validate and normalize a value destined for a GAMS ``$setglobal`` directive.

    Rejects newlines, ASCII control characters, GAMS directive/macro characters
    (``$``, ``%``), quotes, shell metacharacters, and comment delimiters so user
    values can never break out of ``$setglobal`` or inject directives/commands.
    """
    if isinstance(value, Path):
        text = value.as_posix()
    elif isinstance(value, bool):
        text = "on" if value else "off"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise OpenGAMSError(f"Non-finite numeric value for {field_name!r}: {value!r}")
        text = f"{value:g}"
    elif isinstance(value, str):
        text = value
    else:
        raise OpenGAMSError(f"Unsupported value type for {field_name!r}: {type(value).__name__}")

    for ch in text:
        code = ord(ch)
        if ch in _FORBIDDEN_LINE_SEPS or code < 0x20 or code == 0x7F:
            raise OpenGAMSError(
                f"Unsafe control or newline character U+{code:04X} rejected in GAMS setting {field_name!r}"
            )
        if ch in _FORBIDDEN_VALUE_CHARS:
            raise OpenGAMSError(
                f"Unsafe character {ch!r} rejected in GAMS setting {field_name!r}"
            )

    for seq in _FORBIDDEN_SEQUENCES:
        if seq in text:
            raise OpenGAMSError(
                f"Unsafe GAMS comment sequence {seq!r} rejected in GAMS setting {field_name!r}"
            )

    stripped = text.strip()
    if stripped.startswith("*"):
        raise OpenGAMSError(f"Value for {field_name!r} must not start with '*'")

    if is_path and stripped:
        pure = PurePosixPath(stripped)
        if not allow_absolute and (pure.is_absolute() or _WIN_DRIVE_RE.match(stripped)):
            raise OpenGAMSError(
                f"Absolute path is not allowed in GAMS setting {field_name!r}: {stripped!r}"
            )
        if any(part == ".." for part in pure.parts):
            raise OpenGAMSError(
                f"Path traversal '..' is not allowed in GAMS setting {field_name!r}: {stripped!r}"
            )

    return stripped


@dataclass(frozen=True)
class XmlControl:
    """A single parameter/control definition parsed from ``gui/manage.xml``."""

    name: str
    control_type: str = "text"
    default: str = ""
    label: str = ""
    description: str = ""
    choices: tuple[str, ...] = ()
    true_value: str = "on"
    false_value: str = "off"
    required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "control_type": self.control_type,
            "default": self.default,
            "label": self.label,
            "description": self.description,
            "choices": list(self.choices),
            "true_value": self.true_value,
            "false_value": self.false_value,
            "required": self.required,
        }


@dataclass(frozen=True)
class XmlTask:
    """A task block (e.g., ``Prepare GTAP SAM``, ``Baseline``, ``Simulation``) from ``manage.xml``."""

    name: str
    step: str
    gms_file: str
    optdir: str = "opt"
    controls: dict[str, XmlControl] = field(default_factory=dict)

    def get_control(self, name: str) -> Optional[XmlControl]:
        """Case-insensitive lookup of a control by GAMS global name."""
        low = name.lower()
        for key, ctrl in self.controls.items():
            if key.lower() == low:
                return ctrl
        return None

    def defaults(self) -> dict[str, str]:
        """Ordered mapping of control GAMS names to their default string values."""
        return {name: ctrl.default for name, ctrl in self.controls.items() if ctrl.default != ""}

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "step": self.step,
            "gms_file": self.gms_file,
            "optdir": self.optdir,
            "controls": {k: v.to_dict() for k, v in self.controls.items()},
        }


@dataclass(frozen=True)
class ManageXmlSchema:
    """Parsed structure of a MANAGE-WB ``gui/manage.xml`` definition file."""

    source_path: Optional[Path]
    tasks: dict[str, XmlTask]

    def task_for_step(self, step: str) -> Optional[XmlTask]:
        """Find a task matching a canonical step (``data``/``baseline``/``scenario``) or task name."""
        low = re.sub(r"\s+", " ", step.strip()).lower()
        for name, task in self.tasks.items():
            if name.lower() == low or task.step.lower() == low:
                return task
        canonical = _STEP_ALIASES.get(low)
        if canonical is not None:
            for task in self.tasks.values():
                if task.step == canonical:
                    return task
        return None

    def available_countries(self) -> tuple[str, ...]:
        """Collect unique country/region choices declared across tasks in ``manage.xml``."""
        seen: list[str] = []
        for task in self.tasks.values():
            for key in ("regName", "RegGtapName", "country", "region"):
                ctrl = task.get_control(key)
                if ctrl is None:
                    continue
                for candidate in (*ctrl.choices, *([ctrl.default] if ctrl.default else [])):
                    if candidate and candidate not in seen:
                        seen.append(candidate)
        return tuple(seen)

    def available_scenarios(self) -> tuple[str, ...]:
        """Collect unique scenario/shock choices declared across tasks in ``manage.xml``."""
        seen: list[str] = []
        for task in self.tasks.values():
            for key in ("shk_file", "scenario", "shockFile"):
                ctrl = task.get_control(key)
                if ctrl is None:
                    continue
                for candidate in (*ctrl.choices, *([ctrl.default] if ctrl.default else [])):
                    if candidate and candidate not in seen:
                        seen.append(candidate)
        return tuple(seen)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path) if self.source_path is not None else None,
            "tasks": {name: task.to_dict() for name, task in self.tasks.items()},
            "available_countries": list(self.available_countries()),
            "available_scenarios": list(self.available_scenarios()),
        }


def _infer_control_type(tag: str, explicit_type: Optional[str]) -> str:
    if explicit_type:
        low = explicit_type.strip().lower()
        mapping = {
            "combobox": "combo",
            "select": "combo",
            "dropdown": "combo",
            "choice": "combo",
            "checkbox": "checkbox",
            "bool": "checkbox",
            "boolean": "checkbox",
            "toggle": "checkbox",
            "filechooser": "file",
            "filebrowser": "file",
            "file": "file",
            "path": "file",
            "radiobutton": "radio",
            "radio": "radio",
            "spinner": "spinner",
            "int": "spinner",
            "integer": "spinner",
            "number": "spinner",
            "textfield": "text",
            "string": "text",
            "text": "text",
        }
        return mapping.get(low, low)
    low_tag = tag.lower()
    if low_tag in ("combobox", "select", "dropdown"):
        return "combo"
    if low_tag == "checkbox":
        return "checkbox"
    if low_tag in ("filechooser", "filebrowser", "file"):
        return "file"
    if low_tag == "radiobutton":
        return "radio"
    if low_tag == "spinner":
        return "spinner"
    return "text"


def _parse_choices(elem: ET.Element) -> tuple[str, ...]:
    choices: list[str] = []
    raw_attr = _attr_ci(elem, "choices", "values", "items", "options")
    if raw_attr:
        sep = "|" if "|" in raw_attr else ","
        for part in raw_attr.split(sep):
            item = part.strip()
            if item and item not in choices:
                choices.append(item)
    for child in elem:
        if _strip_ns(child.tag).lower() in _CHOICE_TAGS:
            val = _attr_ci(child, "gmsValue", "value", "id", "name", "key")
            if val is None and child.text:
                val = child.text.strip()
            if val is not None:
                val = val.strip()
                if val and val not in choices:
                    choices.append(val)
    return tuple(choices)


_OPTION_GLOBAL_ALIASES: dict[str, str] = {
    "reslim": "resLim",
    "iterlim": "iterlim",
    "solprint": "solprint",
    "limrow": "limrow",
    "limcol": "limcol",
    "profile": "profile",
    "profiletol": "profileTol",
}


def _normalize_xml_control_name(raw_name: str) -> Optional[str]:
    """Normalize a GGIG/manage.xml control ``gamsName`` into a valid GAMS global identifier.

    Returns ``None`` for compile-time directive controls (``$``) that do not map to
    ``$setglobal`` variables.
    """
    cleaned = raw_name.strip()
    if not cleaned or cleaned == "$":
        return None
    m_opt = re.match(r"^option\s+([A-Za-z_][A-Za-z0-9_]*)$", cleaned, re.IGNORECASE)
    if m_opt:
        opt_key = m_opt.group(1)
        return _OPTION_GLOBAL_ALIASES.get(opt_key.lower(), opt_key)
    if not _GAMS_NAME_RE.match(cleaned):
        raise OpenGAMSError(f"Invalid control GAMS name {raw_name!r} in manage.xml")
    return cleaned


def _parse_control_element(elem: ET.Element) -> Optional[XmlControl]:
    tag = _strip_ns(elem.tag).lower()
    raw_name = _attr_ci(elem, "gmsName", "gamsName", "gms", "global", "var", "name", "id", "key")
    if not raw_name:
        raw_name = _child_text_ci(elem, "gmsName", "gamsName", "name", "id")
    if not raw_name:
        return None
    name = _normalize_xml_control_name(raw_name)
    if name is None:
        return None

    raw_type = _attr_ci(elem, "type", "controlType", "kind") or _child_text_ci(elem, "type", "controlType", "kind")
    ctrl_type = _infer_control_type(tag, raw_type)
    true_val = (_attr_ci(elem, "gmsTrue", "trueValue", "onValue") or "on").strip()
    false_val = (_attr_ci(elem, "gmsFalse", "falseValue", "offValue") or "off").strip()

    raw_default = _attr_ci(elem, "default", "defaultValue", "value", "selected", "checked")
    if raw_default is None:
        raw_default = _child_text_ci(elem, "default", "defaultValue", "value", "option")
    if raw_default is None:
        default = ""
    else:
        default = raw_default.strip()
        if ctrl_type == "checkbox":
            low_d = default.lower()
            if low_d in ("true", "1", "yes", "on"):
                default = true_val
            elif low_d in ("false", "0", "no", "off"):
                default = false_val

    choices = _parse_choices(elem)
    if not default and choices and ctrl_type in ("combo", "radio"):
        default = choices[0]

    label = (
        _attr_ci(elem, "label", "text", "title", "caption")
        or _child_text_ci(elem, "title", "label")
        or name
    ).strip()
    description = (
        _attr_ci(elem, "description", "tooltip", "help", "hint")
        or _child_text_ci(elem, "description", "tooltip", "help")
        or ""
    ).strip()
    req_raw = (_attr_ci(elem, "required", "mandatory") or "").strip().lower()
    required = req_raw in ("true", "1", "yes")

    return XmlControl(
        name=name,
        control_type=ctrl_type,
        default=default,
        label=label,
        description=description,
        choices=choices,
        true_value=true_val,
        false_value=false_val,
        required=required,
    )


def _extract_control_tasks(elem: ET.Element) -> list[str]:
    """Return task names listed on a flat GGIG ``<control>`` via ``<tasks>`` child(ren) or attr."""
    raw_entries: list[str] = []
    attr_tasks = _attr_ci(elem, "tasks", "task")
    if attr_tasks:
        raw_entries.append(attr_tasks)
    for child in elem:
        if _strip_ns(child.tag).lower() in ("tasks", "task") and child.text:
            raw_entries.append(child.text)
    out: list[str] = []
    for raw in raw_entries:
        for part in raw.split(","):
            cleaned = re.sub(r"\s+", " ", part.strip())
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _collect_controls(parent: ET.Element, out: dict[str, XmlControl]) -> None:
    for child in parent:
        tag = _strip_ns(child.tag).lower()
        if tag in _TASK_TAGS:
            continue
        if tag in _CONTROL_TAGS:
            ctrl = _parse_control_element(child)
            if ctrl is not None:
                out[ctrl.name] = ctrl
            # Do not descend into choice children (<Option>/<Item>) of a control element
            continue
        _collect_controls(child, out)


def _extract_root_optdir(root: ET.Element) -> Optional[str]:
    for child in root:
        if _strip_ns(child.tag).lower() == "gamsoptionssys":
            raw = _child_text_ci(child, "attr") or (child.text or "").strip()
            m = re.search(r"\boptdir\s*=\s*([^\s]+)", raw, re.IGNORECASE)
            if m:
                return sanitize_gams_value(
                    m.group(1).strip().strip("\"'"),
                    field_name="optdir",
                    is_path=True,
                    allow_absolute=False,
                )
    return None


def _extract_optdir(task_elem: ET.Element, default_optdir: str = "opt") -> str:
    optdir = _attr_ci(task_elem, "optdir", "optDir")
    if not optdir:
        gams_args = _attr_ci(task_elem, "gamsArgs", "args", "options") or ""
        m = re.search(r"\boptdir\s*=\s*([^\s]+)", gams_args, re.IGNORECASE)
        if m:
            optdir = m.group(1).strip().strip("\"'")
    if not optdir:
        return default_optdir
    return sanitize_gams_value(optdir, field_name="optdir", is_path=True, allow_absolute=False)


def _normalize_gms_filename(gms_file: str) -> str:
    cleaned = sanitize_gams_value(gms_file, field_name="gms_file", is_path=True, allow_absolute=False)
    if cleaned and not cleaned.lower().endswith(".gms"):
        cleaned = f"{cleaned}.gms"
    return cleaned


def parse_manage_xml_text(xml_text: str, *, source_path: Optional[Path] = None) -> ManageXmlSchema:
    """Parse MANAGE-WB ``gui/manage.xml`` XML text into a :class:`ManageXmlSchema`.

    Supports both nested ``<task><control .../></task>`` layouts and the upstream GGIG
    flat ``<GGIG><task>...</task><control><tasks>...</tasks></control></GGIG>`` layout.
    """
    if not isinstance(xml_text, str):
        raise OpenGAMSError("XML content must be a string")
    raw_bytes = xml_text.encode("utf-8")
    if len(raw_bytes) > MAX_XML_BYTES:
        raise OpenGAMSError(f"manage.xml exceeds maximum allowed size ({MAX_XML_BYTES} bytes)")
    if _DOCTYPE_OR_ENTITY_RE.search(xml_text):
        raise OpenGAMSError("XML DOCTYPE/ENTITY declarations are rejected for security")

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        loc = f" ({source_path})" if source_path else ""
        raise OpenGAMSError(f"Malformed manage.xml{loc}: {exc}") from exc

    root_optdir = _extract_root_optdir(root) or "opt"

    tasks_meta: list[tuple[str, str, str, str, dict[str, XmlControl]]] = []
    task_elems: list[ET.Element] = []
    for elem in root.iter():
        if elem is root and _strip_ns(elem.tag).lower() not in _TASK_TAGS:
            continue
        if _strip_ns(elem.tag).lower() in _TASK_TAGS:
            # Skip <tasks> inside <control> (singular <task> inside a control is also not a task block)
            if _strip_ns(elem.tag).lower() == "task" and not list(elem) and not elem.attrib:
                continue
            task_elems.append(elem)

    for task_elem in task_elems:
        t_name = (
            _attr_ci(task_elem, "name", "title", "label", "id")
            or _child_text_ci(task_elem, "name", "title")
        )
        if not t_name:
            continue
        t_name = t_name.strip()
        step = _slug_step(t_name)
        raw_gms = (
            _attr_ci(task_elem, "gmsFile", "gamsFile", "gms", "file", "script", "model", "program", "target")
            or _child_text_ci(task_elem, "gmsFile", "gamsFile", "file", "model", "script")
            or _DEFAULT_GMS_FILES.get(step, "run.gms")
        ).strip()
        gms_file = _normalize_gms_filename(raw_gms)
        optdir = _extract_optdir(task_elem, default_optdir=root_optdir)

        controls: dict[str, XmlControl] = {}
        _collect_controls(task_elem, controls)
        tasks_meta.append((t_name, step, gms_file, optdir, controls))

    if not tasks_meta:
        loc = f" ({source_path})" if source_path else ""
        raise OpenGAMSError(f"No task definitions found in manage.xml{loc}")

    # Attach flat root-level <control> elements (upstream GGIG layout) to matching tasks
    task_lookup: dict[str, dict[str, XmlControl]] = {
        re.sub(r"\s+", " ", t_name.strip()).lower(): ctrls
        for t_name, _, _, _, ctrls in tasks_meta
    }
    for child in root:
        if _strip_ns(child.tag).lower() not in _CONTROL_TAGS:
            continue
        ctrl = _parse_control_element(child)
        if ctrl is None:
            continue
        linked_tasks = _extract_control_tasks(child)
        if not linked_tasks:
            # Global control without <tasks> applies to every task
            for _, _, _, _, ctrls in tasks_meta:
                if ctrl.name not in ctrls:
                    ctrls[ctrl.name] = ctrl
        else:
            for t_ref in linked_tasks:
                target_ctrls = task_lookup.get(t_ref.lower())
                if target_ctrls is not None:
                    target_ctrls[ctrl.name] = ctrl

    tasks: dict[str, XmlTask] = {
        t_name: XmlTask(
            name=t_name,
            step=step,
            gms_file=gms_file,
            optdir=optdir,
            controls=controls,
        )
        for t_name, step, gms_file, optdir, controls in tasks_meta
    }

    return ManageXmlSchema(source_path=source_path, tasks=tasks)


def parse_manage_xml(xml_path: str | Path) -> ManageXmlSchema:
    """Read and parse a MANAGE-WB ``gui/manage.xml`` file from disk."""
    path = Path(xml_path)
    if not path.is_file():
        raise OpenGAMSError(f"MANAGE-WB XML settings file not found: {path}")
    size = path.stat().st_size
    if size > MAX_XML_BYTES:
        raise OpenGAMSError(f"manage.xml exceeds maximum allowed size ({MAX_XML_BYTES} bytes): {path}")
    text = path.read_text(encoding="utf-8", errors="strict")
    return parse_manage_xml_text(text, source_path=path)


# ---------------------------------------------------------------------------
# manage.toml settings model + pure-Python TOML reader/writer (Python 3.10+)
# ---------------------------------------------------------------------------


@dataclass
class ManageSettings:
    """User-editable MANAGE-WB project settings stored in ``manage.toml``."""

    country: str = "GHA"
    gtap_version: str = "gtapData9"
    start_year: int = 2015
    end_year: int = 2050
    last_year: int = 2100
    scenarios: tuple[str, ...] = ("none", "numtest")
    sam_file: Optional[str] = None
    bridge_file: Optional[str] = None
    bau_file: Optional[str] = None
    solver: str = "ipopt"
    qcp_solver: str = "ipopt"
    sam_tol: float = 1e-11
    optdir: str = "opt"
    output_gdx: bool = True
    extra_globals: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.country = sanitize_gams_value(self.country, field_name="country")
        if not self.country:
            raise OpenGAMSError("Setting 'country' must not be empty")
        self.gtap_version = sanitize_gams_value(self.gtap_version, field_name="gtap_version")
        self.solver = sanitize_gams_value(self.solver, field_name="solver")
        self.qcp_solver = sanitize_gams_value(self.qcp_solver, field_name="qcp_solver")
        self.optdir = sanitize_gams_value(
            self.optdir or "opt", field_name="optdir", is_path=True, allow_absolute=False
        )

        for field_name in ("start_year", "end_year", "last_year"):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise OpenGAMSError(f"Setting {field_name!r} must be an integer, got {val!r}")
        if not (1900 <= self.start_year <= self.end_year <= 2200):
            raise OpenGAMSError(
                f"Invalid year range: start_year={self.start_year}, end_year={self.end_year}"
            )
        if self.last_year < self.end_year or self.last_year > 2300:
            raise OpenGAMSError(
                f"Invalid last_year={self.last_year}: must be >= end_year ({self.end_year}) and <= 2300"
            )

        if isinstance(self.sam_tol, bool) or not isinstance(self.sam_tol, (int, float)):
            raise OpenGAMSError(f"Setting 'sam_tol' must be numeric, got {self.sam_tol!r}")
        self.sam_tol = float(self.sam_tol)
        if not math.isfinite(self.sam_tol) or not (0.0 < self.sam_tol < 1.0):
            raise OpenGAMSError(f"Setting 'sam_tol' must be a finite number in (0, 1), got {self.sam_tol!r}")

        if not isinstance(self.output_gdx, bool):
            raise OpenGAMSError(f"Setting 'output_gdx' must be a boolean, got {self.output_gdx!r}")

        if isinstance(self.scenarios, str):
            raw_scenarios: Sequence[str] = (self.scenarios,)
        else:
            raw_scenarios = tuple(self.scenarios)
        cleaned_scenarios: list[str] = []
        for scen in raw_scenarios:
            s_val = sanitize_gams_value(scen, field_name="scenarios", is_path=True, allow_absolute=False)
            if not s_val:
                raise OpenGAMSError("Scenario names must not be empty")
            if s_val not in cleaned_scenarios:
                cleaned_scenarios.append(s_val)
        self.scenarios = tuple(cleaned_scenarios)

        if self.sam_file is not None:
            s = sanitize_gams_value(self.sam_file, field_name="sam_file", is_path=True)
            self.sam_file = s or None
        if self.bridge_file is not None:
            b = sanitize_gams_value(self.bridge_file, field_name="bridge_file", is_path=True, allow_absolute=False)
            self.bridge_file = b or None
        if self.bau_file is not None:
            b = sanitize_gams_value(self.bau_file, field_name="bau_file", is_path=True, allow_absolute=False)
            self.bau_file = b or None

        cleaned_extra: dict[str, str] = {}
        for k, v in dict(self.extra_globals).items():
            ck = sanitize_gams_name(k)
            cv = sanitize_gams_value(v, field_name=ck)
            cleaned_extra[ck] = cv
        self.extra_globals = cleaned_extra

    def resolved_bridge_file(self, country: Optional[str] = None) -> str:
        """Default bridge workbook stem for the active country."""
        if self.bridge_file:
            return self.bridge_file
        reg = sanitize_gams_value(country or self.country, field_name="country")
        m = re.search(r"(\d+)$", self.gtap_version)
        suffix = f"_GTAP_{m.group(1)}" if m else ""
        return f"BaseBridge_{reg}{suffix}"

    def resolved_bau_file(self, country: Optional[str] = None) -> str:
        """Default baseline GDX stem for the active country."""
        if self.bau_file:
            return self.bau_file
        reg = sanitize_gams_value(country or self.country, field_name="country")
        return f"{reg}_BaU"

    def to_dict(self) -> dict[str, Any]:
        return {
            "country": self.country,
            "gtap_version": self.gtap_version,
            "start_year": self.start_year,
            "end_year": self.end_year,
            "last_year": self.last_year,
            "scenarios": list(self.scenarios),
            "sam_file": self.sam_file,
            "bridge_file": self.bridge_file,
            "bau_file": self.bau_file,
            "solver": self.solver,
            "qcp_solver": self.qcp_solver,
            "sam_tol": self.sam_tol,
            "optdir": self.optdir,
            "output_gdx": self.output_gdx,
            "extra_globals": dict(self.extra_globals),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ManageSettings:
        """Construct :class:`ManageSettings` from either flat or sectioned TOML dict."""
        merged: dict[str, Any] = {}
        extra_globals: dict[str, str] = {}

        for key, value in data.items():
            if key == "globals" and isinstance(value, Mapping):
                for gk, gv in value.items():
                    extra_globals[str(gk)] = str(gv)
            elif key in ("project", "data", "solver") and isinstance(value, Mapping):
                for sk, sv in value.items():
                    merged[sk] = sv
            elif key == "extra_globals" and isinstance(value, Mapping):
                for gk, gv in value.items():
                    extra_globals[str(gk)] = str(gv)
            else:
                merged[key] = value

        allowed = {
            "country",
            "gtap_version",
            "start_year",
            "end_year",
            "last_year",
            "scenarios",
            "sam_file",
            "bridge_file",
            "bau_file",
            "solver",
            "qcp_solver",
            "sam_tol",
            "optdir",
            "output_gdx",
        }
        unknown = sorted(set(merged) - allowed)
        if unknown:
            raise OpenGAMSError(f"Unknown setting(s) in manage.toml: {', '.join(unknown)}")

        kwargs = {k: v for k, v in merged.items() if v is not None}
        if "scenarios" in kwargs:
            sc = kwargs["scenarios"]
            if not isinstance(sc, (list, tuple)):
                raise OpenGAMSError(f"Setting 'scenarios' must be a list of strings, got {sc!r}")
            kwargs["scenarios"] = tuple(sc)
        if extra_globals:
            kwargs["extra_globals"] = extra_globals
        return cls(**kwargs)


def _toml_quote(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def dumps_manage_toml(settings: ManageSettings) -> str:
    """Serialize :class:`ManageSettings` to clean, human-readable TOML."""
    scen_list = ", ".join(_toml_quote(s) for s in settings.scenarios)
    lines = [
        "# OpenGAMS MANAGE-WB project settings",
        "# Independent open-source configuration (not affiliated with or endorsed by the World Bank or GAMS).",
        "",
        "[project]",
        f"country = {_toml_quote(settings.country)}",
        f"gtap_version = {_toml_quote(settings.gtap_version)}",
        f"start_year = {settings.start_year}",
        f"end_year = {settings.end_year}",
        f"last_year = {settings.last_year}",
        f"scenarios = [{scen_list}]",
        "",
        "[data]",
    ]
    if settings.sam_file is not None:
        lines.append(f"sam_file = {_toml_quote(settings.sam_file)}")
    else:
        lines.append('# sam_file = "inputs/custom_sam.xlsx"')
    if settings.bridge_file is not None:
        lines.append(f"bridge_file = {_toml_quote(settings.bridge_file)}")
    else:
        lines.append(f"# bridge_file = {_toml_quote(settings.resolved_bridge_file())}")
    if settings.bau_file is not None:
        lines.append(f"bau_file = {_toml_quote(settings.bau_file)}")
    else:
        lines.append(f"# bau_file = {_toml_quote(settings.resolved_bau_file())}")

    lines.extend(
        [
            "",
            "[solver]",
            f"solver = {_toml_quote(settings.solver)}",
            f"qcp_solver = {_toml_quote(settings.qcp_solver)}",
            f"sam_tol = {settings.sam_tol:g}",
            f"optdir = {_toml_quote(settings.optdir)}",
            f"output_gdx = {'true' if settings.output_gdx else 'false'}",
        ]
    )
    if settings.extra_globals:
        lines.extend(["", "[globals]"])
        for key, val in settings.extra_globals.items():
            lines.append(f"{key} = {_toml_quote(val)}")
    lines.append("")
    return "\n".join(lines)


def _strip_toml_comment(line: str) -> str:
    in_dq = False
    in_sq = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_dq:
            escaped = True
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == "#" and not in_dq and not in_sq:
            return line[:idx]
    return line


def _parse_toml_scalar(raw: str, line_no: int) -> Any:
    s = raw.strip()
    if not s:
        raise OpenGAMSError(f"manage.toml line {line_no}: missing value")
    if s.startswith('"'):
        if not s.endswith('"') or len(s) < 2:
            raise OpenGAMSError(f"manage.toml line {line_no}: unterminated string")
        inner = s[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\":
                if i + 1 >= len(inner):
                    raise OpenGAMSError(f"manage.toml line {line_no}: trailing backslash in string")
                nxt = inner[i + 1]
                escapes = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
                if nxt not in escapes:
                    raise OpenGAMSError(f"manage.toml line {line_no}: unsupported escape \\{nxt}")
                out.append(escapes[nxt])
                i += 2
            elif ch == '"':
                raise OpenGAMSError(f"manage.toml line {line_no}: unescaped quote inside string")
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if s.startswith("'"):
        if not s.endswith("'") or len(s) < 2:
            raise OpenGAMSError(f"manage.toml line {line_no}: unterminated literal string")
        inner = s[1:-1]
        if "'" in inner:
            raise OpenGAMSError(f"manage.toml line {line_no}: unescaped single quote in literal string")
        return inner
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        body = s[1:-1].strip()
        if not body:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_dq = False
        in_sq = False
        escaped = False
        for ch in body:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if ch == "\\" and in_dq:
                buf.append(ch)
                escaped = True
                continue
            if ch == '"' and not in_sq:
                in_dq = not in_dq
                buf.append(ch)
            elif ch == "'" and not in_dq:
                in_sq = not in_sq
                buf.append(ch)
            elif ch == "," and not in_dq and not in_sq:
                part = "".join(buf).strip()
                if part:
                    items.append(_parse_toml_scalar(part, line_no))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar(tail, line_no))
        return items
    clean_num = s.replace("_", "")
    if re.fullmatch(r"[+-]?\d+", clean_num):
        return int(clean_num)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?", clean_num):
        return float(clean_num)
    raise OpenGAMSError(f"manage.toml line {line_no}: invalid TOML value {raw!r}")


def _parse_simple_toml(text: str) -> dict[str, Any]:
    """Minimal strict pure-Python TOML parser for Python 3.10 compatibility."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", section):
                raise OpenGAMSError(f"manage.toml line {line_no}: invalid section header {line!r}")
            target = root.setdefault(section, {})
            if not isinstance(target, dict):
                raise OpenGAMSError(f"manage.toml line {line_no}: section {section!r} collides with key")
            current = target
            continue
        if "=" not in line:
            raise OpenGAMSError(f"manage.toml line {line_no}: expected 'key = value'")
        key, val_raw = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key):
            raise OpenGAMSError(f"manage.toml line {line_no}: invalid key {key!r}")
        if key in current:
            raise OpenGAMSError(f"manage.toml line {line_no}: duplicate key {key!r}")
        current[key] = _parse_toml_scalar(val_raw, line_no)
    return root


def loads_manage_toml(text: str) -> ManageSettings:
    """Parse ``manage.toml`` text into a validated :class:`ManageSettings`."""
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except Exception as exc:
            raise OpenGAMSError(f"Invalid manage.toml syntax: {exc}") from exc
    else:
        data = _parse_simple_toml(text)
    return ManageSettings.from_dict(data)


def read_manage_toml(path: str | Path) -> ManageSettings:
    """Read and parse a ``manage.toml`` file from disk."""
    toml_path = Path(path)
    if not toml_path.is_file():
        raise OpenGAMSError(f"Settings file not found: {toml_path}")
    return loads_manage_toml(toml_path.read_text(encoding="utf-8"))


def write_manage_toml(path: str | Path, settings: ManageSettings) -> Path:
    """Write ``manage.toml`` atomically and return its path."""
    dest = Path(path)
    content = dumps_manage_toml(settings)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".manage_toml_", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


# ---------------------------------------------------------------------------
# fromGuiToRun.gms generation
# ---------------------------------------------------------------------------


def _unwrap_settings_and_schema(
    settings_or_project: Any,
    xml_schema: Optional[ManageXmlSchema],
) -> tuple[ManageSettings, Optional[ManageXmlSchema]]:
    if isinstance(settings_or_project, ManageSettings):
        return settings_or_project, xml_schema
    if hasattr(settings_or_project, "settings") and isinstance(settings_or_project.settings, ManageSettings):
        schema = xml_schema if xml_schema is not None else getattr(settings_or_project, "xml_schema", None)
        return settings_or_project.settings, schema
    raise OpenGAMSError(
        f"Expected ManageSettings or ProjectConfig, got {type(settings_or_project).__name__}"
    )


def _set_ci(mapping: dict[str, str], name: str, value: str) -> None:
    """Insert or update ``name`` in ``mapping`` case-insensitively while preserving key order."""
    low = name.lower()
    for existing in list(mapping.keys()):
        if existing.lower() == low:
            mapping[existing] = value
            return
    mapping[name] = value


def step_gams_args(
    settings_or_project: Any,
    step: str = "baseline",
    *,
    xml_schema: Optional[ManageXmlSchema] = None,
) -> dict[str, str]:
    """Return GAMS CLI/preprocessor arguments (including ``optdir=opt``) for a MANAGE-WB step."""
    settings, schema = _unwrap_settings_and_schema(settings_or_project, xml_schema)
    canonical = normalize_step(step)
    optdir = settings.optdir
    if schema is not None:
        task = schema.task_for_step(canonical)
        if task is not None and not settings.optdir:
            optdir = task.optdir
    return {
        "optdir": sanitize_gams_value(optdir or "opt", field_name="optdir", is_path=True, allow_absolute=False)
    }


# What a step sets itself from the settings and the choices for the run
STEP_GLOBALS = frozenset((
    "java curdir datdir scrdir task version regname qcpsolver samtol reggtapname bridgefile firstsimyear startyear lastyear "
    "lastsimyear shk_file nlpsolver outputgdx baufile optdir samfile out"
).split())


def resolve_step_globals(
    settings_or_project: Any,
    step: str,
    *,
    scenario: Optional[str] = None,
    xml_schema: Optional[ManageXmlSchema] = None,
    country: Optional[str] = None,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    sam_file: Optional[str | Path] = None,
    overrides: Optional[Mapping[str, Any]] = None,
) -> tuple[dict[str, str], str, dict[str, str]]:
    """Resolve ordered GAMS ``$setglobal`` pairs, target ``.gms`` file, and ``gams_args`` for a step.

    Returns ``(globals_dict, gms_file, gams_args)``.
    """
    settings, schema = _unwrap_settings_and_schema(settings_or_project, xml_schema)
    canonical = normalize_step(step)

    eff_country = sanitize_gams_value(country if country is not None else settings.country, field_name="country")
    if not eff_country:
        raise OpenGAMSError("Country code must not be empty")

    eff_start = settings.start_year if start_year is None else start_year
    eff_end = settings.end_year if end_year is None else end_year
    if isinstance(eff_start, bool) or not isinstance(eff_start, int):
        raise OpenGAMSError(f"start_year must be an integer, got {eff_start!r}")
    if isinstance(eff_end, bool) or not isinstance(eff_end, int):
        raise OpenGAMSError(f"end_year must be an integer, got {eff_end!r}")
    if not (1900 <= eff_start <= eff_end <= 2200):
        raise OpenGAMSError(f"Invalid simulation years: start_year={eff_start}, end_year={eff_end}")

    eff_sam = sam_file if sam_file is not None else settings.sam_file
    clean_sam = (
        sanitize_gams_value(eff_sam, field_name="sam_file", is_path=True)
        if eff_sam is not None
        else None
    )

    task = schema.task_for_step(canonical) if schema is not None else None
    gms_file = task.gms_file if task is not None else _DEFAULT_GMS_FILES[canonical]
    gams_args = step_gams_args(settings, canonical, xml_schema=schema)

    resolved: dict[str, str] = {}
    # Standard GGIG runtime globals expected by inc/title.inc, inc/opt.inc, and gtapSamV6.gms
    _set_ci(resolved, "JAVA", "on")
    _set_ci(resolved, "curDir", ".")
    _set_ci(resolved, "datDir", "dat")
    _set_ci(resolved, "scrdir", "scr")

    if task is not None:
        for ctrl_name, ctrl_default in task.defaults().items():
            resolved[sanitize_gams_name(ctrl_name)] = sanitize_gams_value(ctrl_default, field_name=ctrl_name)

    if not any(k.lower() == "reslim" for k in resolved):
        _set_ci(resolved, "resLim", "30")

    task_title = task.name if task is not None else _CANONICAL_TASK_NAMES[canonical]
    _set_ci(resolved, "task", sanitize_gams_value(task_title, field_name="task"))

    if canonical == "data":
        _set_ci(resolved, "Version", sanitize_gams_value(settings.gtap_version, field_name="Version"))
        _set_ci(resolved, "regName", eff_country)
        _set_ci(resolved, "QCPSolver", sanitize_gams_value(settings.qcp_solver, field_name="QCPSolver"))
        _set_ci(resolved, "samTol", sanitize_gams_value(settings.sam_tol, field_name="samTol"))
    elif canonical == "baseline":
        _set_ci(resolved, "RegGtapName", eff_country)
        _set_ci(
            resolved,
            "bridgeFile",
            sanitize_gams_value(
                settings.resolved_bridge_file(eff_country),
                field_name="bridgeFile",
                is_path=True,
                allow_absolute=False,
            ),
        )
        _set_ci(resolved, "firstSimYear", str(eff_start))
        _set_ci(resolved, "lastYear", str(max(settings.last_year, eff_end)))
        _set_ci(resolved, "lastSimYear", str(eff_end))
        _set_ci(resolved, "shk_file", "none")
        _set_ci(resolved, "nlpSolver", sanitize_gams_value(settings.solver, field_name="nlpSolver"))
        _set_ci(resolved, "outputGDX", "on" if settings.output_gdx else "off")
    elif canonical == "scenario":
        eff_scenario = scenario
        if eff_scenario is None:
            if not settings.scenarios:
                raise OpenGAMSError("Scenario step requires a scenario name (none configured in manage.toml)")
            eff_scenario = settings.scenarios[0]
        clean_scenario = sanitize_gams_value(eff_scenario, field_name="shk_file", is_path=True, allow_absolute=False)
        if not clean_scenario:
            raise OpenGAMSError("Scenario name must not be empty")
        _set_ci(resolved, "RegGtapName", eff_country)
        _set_ci(
            resolved,
            "bauFile",
            sanitize_gams_value(
                settings.resolved_bau_file(eff_country),
                field_name="bauFile",
                is_path=True,
                allow_absolute=False,
            ),
        )
        _set_ci(resolved, "firstSimYear", str(eff_start))
        _set_ci(resolved, "lastSimYear", str(eff_end))
        _set_ci(resolved, "shk_file", clean_scenario)
        _set_ci(resolved, "nlpSolver", sanitize_gams_value(settings.solver, field_name="nlpSolver"))
        _set_ci(resolved, "outputGDX", "on" if settings.output_gdx else "off")

    _set_ci(resolved, "optdir", gams_args["optdir"])
    if clean_sam:
        _set_ci(resolved, "samFile", clean_sam)

    for key, val in settings.extra_globals.items():
        _set_ci(resolved, sanitize_gams_name(key), sanitize_gams_value(val, field_name=key))

    if overrides:
        for key, val in overrides.items():
            ck = sanitize_gams_name(key)
            low_k = ck.lower()
            is_path_key = low_k in {"samfile", "bridgefile", "baufile", "shk_file", "optdir"}
            allow_abs = low_k == "samfile"
            cv = sanitize_gams_value(val, field_name=ck, is_path=is_path_key, allow_absolute=allow_abs)
            _set_ci(resolved, ck, cv)

    return resolved, gms_file, gams_args


def _format_setglobal(name: str, value: str) -> str:
    clean_name = sanitize_gams_name(name)
    clean_val = sanitize_gams_value(value, field_name=clean_name)
    if clean_val == "" or any(ch.isspace() for ch in clean_val):
        return f'$setglobal {clean_name} "{clean_val}"'
    return f"$setglobal {clean_name} {clean_val}"


def render_from_gui_to_run(
    settings_or_project: Any,
    step: str,
    *,
    scenario: Optional[str] = None,
    xml_schema: Optional[ManageXmlSchema] = None,
    country: Optional[str] = None,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    sam_file: Optional[str | Path] = None,
    overrides: Optional[Mapping[str, Any]] = None,
) -> str:
    """Render the complete contents of ``fromGuiToRun.gms`` for a MANAGE-WB step."""
    canonical = normalize_step(step)
    resolved, gms_file, gams_args = resolve_step_globals(
        settings_or_project,
        canonical,
        scenario=scenario,
        xml_schema=xml_schema,
        country=country,
        start_year=start_year,
        end_year=end_year,
        sam_file=sam_file,
        overrides=overrides,
    )
    lines = [
        "* Auto-generated by OpenGAMS manage (fromGuiToRun.gms)",
        f"* Step: {canonical} | Program: {gms_file} | optdir={gams_args['optdir']}",
        "",
    ]
    for key, val in resolved.items():
        lines.append(_format_setglobal(key, val))
    lines.append("")
    return "\n".join(lines)


def write_from_gui_to_run(
    target_dir: str | Path,
    settings_or_project: Any,
    step: str,
    *,
    scenario: Optional[str] = None,
    xml_schema: Optional[ManageXmlSchema] = None,
    country: Optional[str] = None,
    start_year: Optional[int] = None,
    end_year: Optional[int] = None,
    sam_file: Optional[str | Path] = None,
    overrides: Optional[Mapping[str, Any]] = None,
    filename: str = "fromGuiToRun.gms",
) -> Path:
    """Write ``fromGuiToRun.gms`` atomically inside ``target_dir`` and return its path."""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise OpenGAMSError(f"Invalid target filename for fromGuiToRun: {filename!r}")
    content = render_from_gui_to_run(
        settings_or_project,
        step,
        scenario=scenario,
        xml_schema=xml_schema,
        country=country,
        start_year=start_year,
        end_year=end_year,
        sam_file=sam_file,
        overrides=overrides,
    )
    dest_dir = Path(target_dir)
    if not dest_dir.is_dir():
        raise OpenGAMSError(f"Target directory does not exist: {dest_dir}")
    dest = dest_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=".fromGuiToRun_", suffix=".tmp", dir=str(dest_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest
