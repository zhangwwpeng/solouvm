from hashlib import sha1


def build_path(mode: str, simulator: str | None, key: str) -> str:
    parts = (mode, simulator, key) if simulator else (mode, key)
    return "/".join((".solouvm", "build", *parts))


def root_build_key(key: str, b_root: str) -> str:
    return f"{key}-b{sha1(b_root.encode()).hexdigest()[:12]}"


def check_path(simulator: str) -> str:
    return f".solouvm/check/{simulator}"
