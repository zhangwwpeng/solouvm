def build_path(mode: str, simulator: str | None, key: str) -> str:
    parts = (mode, simulator, key) if simulator else (mode, key)
    return "/".join((".solouvm", "build", *parts))


def check_path(simulator: str) -> str:
    return f".solouvm/check/{simulator}"
