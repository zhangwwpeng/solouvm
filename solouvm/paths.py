import re
from hashlib import sha1


def try_sort_key(name: str) -> tuple[str, int, str]:
    suffix = re.search(r"[0-9]+\Z", name)
    if suffix is None:
        return name, 0, name
    return name[: suffix.start()], int(suffix.group()), name


def build_path(mode: str, simulator: str | None, key: str) -> str:
    parts = (mode, simulator, key) if simulator else (mode, key)
    return "/".join((".solouvm", "build", *parts))


def lib_build_path(lib: str, mode: str, simulator: str, key: str) -> str:
    return f".solouvm/build/libs/{lib}/{mode}/{simulator}/{key}"


def root_build_key(key: str, b_root: str) -> str:
    return f"{key}-b{sha1(b_root.encode()).hexdigest()[:12]}"


def check_path(simulator: str) -> str:
    return f".solouvm/check/{simulator}"
