from pathlib import PurePosixPath


def validate_local_icon(manifest, root, files=None):
    icon = manifest.get("display", {}).get("icon", {})
    if icon.get("type") != "local":
        return
    name = icon["value"]
    relative = PurePosixPath(name)
    if (relative.is_absolute() or "\\" in name or ":" in name
            or any(part in {"", ".", ".."} for part in name.split("/"))):
        raise ValueError(f"Unsafe local icon path: {name}")
    if files is not None:
        if name not in files:
            raise ValueError(f"Local icon missing from tracked archive files: {name}")
        content = files[name]
    else:
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError(f"Missing or out-of-tree local icon: {name}")
        with path.open("rb") as source:
            content = source.read(512 * 1024 + 1)
    if not 0 < len(content) <= 512 * 1024:
        raise ValueError(f"Invalid local icon size: {name}")
    if relative.suffix.lower() != ".png" or not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"Expected a PNG local icon: {name}")
