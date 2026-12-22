"""Pure-stdlib YAML subset parser and environment variable lookup (zero local imports)."""
from __future__ import annotations

import json
import os
import re
from typing import Any, Mapping


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "" or val in ("null", "~", "None"):
        return None
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except Exception:
                return val[1:-1]
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except Exception:
            try:
                return json.loads(val.replace("'", '"'))
            except Exception:
                inner = val[1:-1].strip()
                return [_parse_scalar(part) for part in inner.split(",") if part.strip()] if inner else []
    if val.startswith("{") and val.endswith("}"):
        try:
            return json.loads(val)
        except Exception:
            return {}
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def _split_yaml_key_val(txt: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(txt):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            return txt[:idx].strip().strip("'\""), txt[idx + 1 :].strip()
    return None


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse standard config YAML (nested dicts, lists of scalars/dicts, inline JSON arrays) with stdlib only."""
    cleaned_lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = _strip_yaml_comment(raw_line)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        cleaned_lines.append((indent, stripped.strip()))

    def _parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(cleaned_lines):
            return {}, index
        first_indent, first_text = cleaned_lines[index]
        if first_text.startswith("- "):
            items: list[Any] = []
            while index < len(cleaned_lines):
                ind, txt = cleaned_lines[index]
                if ind < min_indent or not txt.startswith("- "):
                    break
                if ind > first_indent:
                    break
                rest = txt[2:].strip()
                if not rest:
                    child, index = _parse_block(index + 1, ind + 1)
                    items.append(child)
                    continue
                kv = _split_yaml_key_val(rest) if not rest.startswith(("[", "{")) else None
                if kv is not None:
                    key_s, vraw_s = kv
                    entry: dict[str, Any] = {}
                    if vraw_s:
                        entry[key_s] = _parse_scalar(vraw_s)
                        index += 1
                    else:
                        if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > ind:
                            child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                            entry[key_s] = child
                        else:
                            entry[key_s] = {}
                            index += 1
                    while index < len(cleaned_lines) and cleaned_lines[index][0] > ind:
                        sub_ind, sub_txt = cleaned_lines[index]
                        sub_kv = _split_yaml_key_val(sub_txt) if not sub_txt.startswith("- ") else None
                        if sub_kv is None:
                            break
                        sk_s, sv_s = sub_kv
                        if sv_s:
                            entry[sk_s] = _parse_scalar(sv_s)
                            index += 1
                        else:
                            if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > sub_ind:
                                sub_child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                                entry[sk_s] = sub_child
                            else:
                                entry[sk_s] = {}
                                index += 1
                    items.append(entry)
                else:
                    items.append(_parse_scalar(rest))
                    index += 1
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(cleaned_lines):
            ind, txt = cleaned_lines[index]
            if ind < min_indent:
                break
            if ind > first_indent:
                break
            kv = _split_yaml_key_val(txt) if not txt.startswith("- ") else None
            if kv is None:
                break
            key_s, vraw_s = kv
            if vraw_s:
                mapping[key_s] = _parse_scalar(vraw_s)
                index += 1
            else:
                if index + 1 < len(cleaned_lines) and cleaned_lines[index + 1][0] > ind:
                    child, index = _parse_block(index + 1, cleaned_lines[index + 1][0])
                    mapping[key_s] = child
                else:
                    mapping[key_s] = {}
                    index += 1
        return mapping, index

    parsed, _ = _parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def _read_windows_user_env(name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val).strip()
    except OSError:
        return ""


def get_env(names: tuple[str, ...], env: Mapping[str, str] | None = None, default: str = "") -> str:
    src = env if env is not None else os.environ
    for name in names:
        if not name:
            continue
        val = str(src.get(name) or "").strip()
        if val:
            return val
    if env is None:
        for name in names:
            if not name:
                continue
            val = _read_windows_user_env(name)
            if val:
                return val
    return default
