#!/usr/bin/env python3
"""在地图 ZIP 中随机替换路牌和各圈障碍参数。

当前地图使用 RoadSignR.glb 作为左转路牌，使用 RoadSignL.glb 作为右转路牌。
这两个文件名可以通过参数调整，因为它们属于当前地图的配置，而不是固定的
GLB 规则。

路牌图片从现有的左转、右转图片池中选择。障碍布局从 ``障碍提取`` 下的 JSON
文件池中选择：

* 原始圈编号 0 和 1 共用 ``第一圈`` 文件池；
* 原始圈编号 2 使用 ``第二圈`` 文件池；
* 原始圈编号 3 使用 ``第三圈`` 文件池；
* 原始圈编号 4（可见的第 5 圈）保持不变。

替换时保留目标对象的 ID 和原始零基 ``appearLaps``，确保已有的对象引用和圈
激活逻辑有效。其他障碍参数从随机选中的布局中替换。脚本原地更新 ZIP 前不
创建备份。每次选择都会排除当前正在使用的相同图片或障碍布局；只有在没有
可用替代内容时才会保留原内容。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import mimetypes
import os
import random
import stat
import struct
import sys
import tempfile
import zipfile
from pathlib import Path



DEFAULT_MAP_ZIP = "地图.zip"

MAP_ENGLISH_STEMS = {
    "\u5730\u56fe": "map",
    "\u5b89\u5fbd": "anhui",
    "\u4e1c\u5317": "northeast",
    "\u534e\u5317": "north_china",
    "\u534e\u4e1c": "east_china",
    "\u534e\u5357": "south_china",
    "\u5c71\u4e1c": "shandong",
    "\u897f\u90e8": "west_china",
    "\u6d59\u6c5f": "zhejiang",
    "\u81ea\u52361": "self_made_1",
    "\u81ea\u52362": "self_made_2",
    "\u603b\u51b3\u8d5b1": "final_1",
    "\u603b\u51b3\u8d5b2": "final_2",
}

DEFAULT_POOL_DIR = "\u8def\u724c\u63d0\u53d6"
DEFAULT_OBSTACLE_POOL_DIR = "\u969c\u788d\u63d0\u53d6"
LEFT_POOL_DIR = "\u5de6\u8f6c"
RIGHT_POOL_DIR = "\u53f3\u8f6c"
LEFT_MODEL = "RoadSignR.glb"
RIGHT_MODEL = "RoadSignL.glb"
OBSTACLE_MODELS = frozenset({"model.glb", "model1.glb", "car.glb"})
OBSTACLE_LAP_GROUPS = (
    ((0, 1), "\u7b2c\u4e00\u5708"),
    ((2,), "\u7b2c\u4e8c\u5708"),
    ((3,), "\u7b2c\u4e09\u5708"),
)
OBSTACLE_PRESERVED_FIELDS = frozenset(
    {"ID", "appearLaps", "sourceAppearLaps", "lapNumber"}
)
GLB_JSON = 0x4E4F534A
GLB_BIN = 0x004E4942


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Randomize road-sign textures and per-lap obstacle parameters in a map ZIP."
    )
    parser.add_argument(
        "--map-zip",
        type=Path,
        default=None,
        help="Map ZIP path (default: final road-sign map next to this script).",
    )
    parser.add_argument(
        "--pool-dir",
        type=Path,
        default=None,
        help="Directory containing left_turn and right_turn folders (next to this script by default).",
    )
    parser.add_argument(
        "--obstacle-pool-dir",
        type=Path,
        default=None,
        help="Directory containing the per-lap obstacle JSON folders (next to this script by default).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional seed for reproducible selection. Omit for a fresh random choice.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Choose and validate signs/obstacles without modifying the ZIP.",
    )
    parser.add_argument(
        "--left-model",
        default=LEFT_MODEL,
        help="GLB used for the left-turn sign (default: RoadSignR.glb).",
    )
    parser.add_argument(
        "--right-model",
        default=RIGHT_MODEL,
        help="GLB used for the right-turn sign (default: RoadSignL.glb).",
    )
    return parser.parse_args()


def pick_image(folder: Path, rng: random.Random, excluded_digest: bytes | None = None) -> Path:
    choices = sorted(
        p
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg"}
    )
    if not choices:
        raise FileNotFoundError(f"No PNG/JPG images found in {folder}")
    if excluded_digest is not None:
        alternatives = [
            path
            for path in choices
            if hashlib.sha256(path.read_bytes()).digest() != excluded_digest
        ]
        if not alternatives:
            raise ValueError(f"No different image found in {folder}")
        choices = alternatives
    return rng.choice(choices)


def display_sign_name(image_path: Path) -> str:
    """返回路牌图片的主体名称，去掉扩展名和方向后缀。"""
    name = image_path.stem
    for suffix in ("_left_turn", "_right_turn"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def is_obstacle_object(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return value.get("type") == "static" and value.get("name") in OBSTACLE_MODELS


def load_obstacle_layouts(folder: Path) -> list[tuple[Path, list[dict], str]]:
    paths = sorted(path for path in folder.glob("*.json") if path.is_file())
    if not paths:
        raise FileNotFoundError(f"No obstacle JSON files found in {folder}")

    layouts = []
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid obstacle JSON: {path}: {error}") from error
        obstacles = payload.get("obstacles")
        if not isinstance(obstacles, list) or not all(
            is_obstacle_object(obstacle) for obstacle in obstacles
        ):
            raise ValueError(f"Invalid obstacle list in {path}")
        layouts.append((path, copy.deepcopy(obstacles), path.stem))
    return layouts


def obstacle_parameter_signature(obstacles: list[dict]) -> list[dict]:
    """生成不包含对象 ID 和圈控制字段的障碍参数签名。"""
    return [
        {
            key: value
            for key, value in obstacle.items()
            if key not in OBSTACLE_PRESERVED_FIELDS
        }
        for obstacle in obstacles
    ]


def pick_obstacle_layout(
    folder: Path,
    target_count: int,
    rng: random.Random,
    current_obstacles: list[dict] | None = None,
) -> tuple[Path, list[dict], str]:
    layouts = load_obstacle_layouts(folder)
    matching = [layout for layout in layouts if len(layout[1]) == target_count]
    if not matching:
        available = sorted({len(obstacles) for _, obstacles, _ in layouts})
        raise ValueError(
            f"No obstacle layout with {target_count} objects in {folder}; "
            f"available counts: {available}"
        )
    if current_obstacles is not None:
        current_signature = obstacle_parameter_signature(current_obstacles)
        alternatives = [
            layout
            for layout in matching
            if obstacle_parameter_signature(layout[1]) != current_signature
        ]
        if alternatives:
            matching = alternatives
    return rng.choice(matching)


def replace_obstacle_group(
    objects: list[dict],
    source_laps: tuple[int, ...],
    pool_folder: Path,
    rng: random.Random,
) -> dict[str, object] | None:
    targets = [
        obstacle
        for obstacle in objects
        if is_obstacle_object(obstacle)
        and any(lap in obstacle.get("appearLaps", []) for lap in source_laps)
    ]
    if not targets:
        return None

    source_path, source_obstacles, source_map = pick_obstacle_layout(
        pool_folder, len(targets), rng, targets
    )
    target_ids = [obstacle.get("ID") for obstacle in targets]
    source_ids = [obstacle.get("ID") for obstacle in source_obstacles]

    for target, source in zip(targets, source_obstacles):
        for key, value in source.items():
            if key not in OBSTACLE_PRESERVED_FIELDS:
                target[key] = copy.deepcopy(value)

    return {
        "source": source_path.name,
        "sourceMap": source_map,
        "targetCount": len(targets),
        "targetIDs": target_ids,
        "sourceIDs": source_ids,
    }


def randomize_obstacles(
    objects_payload: dict,
    obstacle_pool_root: Path,
    rng: random.Random,
) -> tuple[bytes | None, list[tuple[tuple[int, ...], str, dict[str, object] | None]]]:
    objects = objects_payload.get("objects")
    if not isinstance(objects, list) or not all(isinstance(item, dict) for item in objects):
        raise ValueError("objects.json must contain an objects list")

    changes = []
    changed = False
    for source_laps, folder_name in OBSTACLE_LAP_GROUPS:
        pool_folder = obstacle_pool_root / folder_name
        change = replace_obstacle_group(objects, source_laps, pool_folder, rng)
        changes.append((source_laps, folder_name, change))
        changed = changed or change is not None

    if not changed:
        return None, changes
    data = json.dumps(objects_payload, ensure_ascii=False, indent=4).encode("utf-8")
    return data + b"\n", changes


def read_glb_chunks(data: bytes):
    if len(data) < 12 or data[:4] != b"glTF":
        raise ValueError("Not a GLB file")
    version, declared_length = struct.unpack_from("<II", data, 4)
    if version != 2:
        raise ValueError(f"Unsupported GLB version: {version}")
    if declared_length > len(data):
        raise ValueError("GLB declares a length larger than the file")

    chunks = []
    offset = 12
    while offset + 8 <= declared_length:
        length, chunk_type = struct.unpack_from("<II", data, offset)
        start = offset + 8
        end = start + length
        if end > declared_length:
            raise ValueError("GLB chunk exceeds the declared file length")
        chunks.append((chunk_type, data[start:end]))
        offset = end
    if offset != declared_length:
        raise ValueError("GLB has trailing bytes outside its chunks")
    return chunks


def replace_glb_image(glb_data: bytes, image_path: Path) -> bytes:
    chunks = read_glb_chunks(glb_data)
    json_index = next((i for i, (kind, _) in enumerate(chunks) if kind == GLB_JSON), None)
    bin_index = next((i for i, (kind, _) in enumerate(chunks) if kind == GLB_BIN), None)
    if json_index is None or bin_index is None:
        raise ValueError("GLB must contain JSON and BIN chunks")

    document = json.loads(chunks[json_index][1].decode("utf-8"))
    images = document.get("images") or []
    if not images or "bufferView" not in images[0]:
        raise ValueError("GLB does not contain an embedded image bufferView")
    buffer_views = document.get("bufferViews") or []
    image_view_index = images[0]["bufferView"]
    if image_view_index >= len(buffer_views):
        raise ValueError("Image bufferView index is invalid")

    image_view = buffer_views[image_view_index]
    old_start = image_view.get("byteOffset", 0)
    old_length = image_view["byteLength"]
    old_end = old_start + old_length
    old_bin = chunks[bin_index][1]
    if old_start < 0 or old_end > len(old_bin):
        raise ValueError("Image bufferView is outside the BIN chunk")

    new_image = image_path.read_bytes()
    new_bin = old_bin[:old_start] + new_image + old_bin[old_end:]
    delta = len(new_image) - old_length

    for index, view in enumerate(buffer_views):
        start = view.get("byteOffset", 0)
        length = view["byteLength"]
        end = start + length
        if index == image_view_index:
            view["byteLength"] = len(new_image)
        elif start < old_end and end > old_start:
            raise ValueError(
                f"Image bufferView overlaps bufferView {index}; refusing to rewrite GLB"
            )
        elif start >= old_end and "byteOffset" in view:
            view["byteOffset"] = start + delta

    mime_type, _ = mimetypes.guess_type(image_path.name)
    if mime_type not in {"image/png", "image/jpeg"}:
        raise ValueError(f"Unsupported image type: {image_path.name}")
    images[0]["mimeType"] = mime_type
    images[0]["name"] = image_path.name
    if document.get("buffers"):
        document["buffers"][0]["byteLength"] = len(new_bin)

    json_data = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    json_data += b" " * ((-len(json_data)) % 4)
    new_bin_chunk = new_bin + b"\0" * ((-len(new_bin)) % 4)

    output = bytearray()
    output.extend(b"glTF")
    output.extend(struct.pack("<II", 2, 0))
    for index, (kind, payload) in enumerate(chunks):
        if index == json_index:
            payload = json_data
        elif index == bin_index:
            payload = new_bin_chunk
        output.extend(struct.pack("<II", len(payload), kind))
        output.extend(payload)
    struct.pack_into("<I", output, 8, len(output))
    return bytes(output)


def get_glb_image_info(glb_data: bytes) -> tuple[str, bytes]:
    chunks = read_glb_chunks(glb_data)
    json_chunk = next((payload for kind, payload in chunks if kind == GLB_JSON), None)
    bin_chunk = next((payload for kind, payload in chunks if kind == GLB_BIN), None)
    if json_chunk is None or bin_chunk is None:
        raise ValueError("GLB must contain JSON and BIN chunks")
    document = json.loads(json_chunk.decode("utf-8"))
    images = document.get("images") or []
    if not images or "bufferView" not in images[0]:
        raise ValueError("GLB does not contain an embedded image bufferView")
    view = document["bufferViews"][images[0]["bufferView"]]
    start = view.get("byteOffset", 0)
    end = start + view["byteLength"]
    if start < 0 or end > len(bin_chunk):
        raise ValueError("Image bufferView is outside the BIN chunk")
    image_name = images[0].get("name", "<embedded image>")
    return image_name, hashlib.sha256(bin_chunk[start:end]).digest()


def copy_zip_info(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
    result = copy.copy(info)
    result.header_offset = 0
    return result


def rewrite_map_zip(
    source: Path,
    replacements: dict[str, bytes],
) -> None:
    source = source.resolve()
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=source.stem + ".", suffix=".tmp.zip", dir=source.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)

        replaced = set()
        with zipfile.ZipFile(source, "r") as source_zip, zipfile.ZipFile(
            temp_path, "w", allowZip64=True
        ) as target_zip:
            for info in source_zip.infolist():
                data = source_zip.read(info.filename)
                normalized = info.filename.replace("\\", "/")
                if normalized in replacements:
                    data = replacements[normalized]
                    replaced.add(normalized)
                target_zip.writestr(copy_zip_info(info), data)

        missing = set(replacements) - replaced
        if missing:
            raise FileNotFoundError("Missing target entries in map ZIP: " + ", ".join(sorted(missing)))
        # 提供的地图压缩包在 Windows 上通常带有只读属性。
        # 这里只清除该属性，以便原子替换能够成功。
        if os.name == "nt":
            os.chmod(source, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temp_path, source)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def main() -> int:
    args = parse_args()
    script_dir = Path(__file__).resolve().parent
    map_zip = (args.map_zip if args.map_zip is not None else script_dir / DEFAULT_MAP_ZIP).resolve()
    pool_dir = (args.pool_dir if args.pool_dir is not None else script_dir / DEFAULT_POOL_DIR).resolve()
    obstacle_pool_dir = (
        args.obstacle_pool_dir
        if args.obstacle_pool_dir is not None
        else script_dir / DEFAULT_OBSTACLE_POOL_DIR
    ).resolve()
    if not map_zip.is_file():
        raise FileNotFoundError(f"Map ZIP not found: {map_zip}")
    if not pool_dir.is_dir():
        raise FileNotFoundError(f"Pool directory not found: {pool_dir}")
    if not obstacle_pool_dir.is_dir():
        raise FileNotFoundError(f"Obstacle pool directory not found: {obstacle_pool_dir}")

    with zipfile.ZipFile(map_zip, "r") as source_zip:
        left_glb = source_zip.read(f"models/{args.left_model}")
        right_glb = source_zip.read(f"models/{args.right_model}")
        objects_payload = json.loads(source_zip.read("objects.json").decode("utf-8"))

    _, left_old_digest = get_glb_image_info(left_glb)
    _, right_old_digest = get_glb_image_info(right_glb)
    rng = random.Random(args.seed) if args.seed is not None else random.SystemRandom()
    left_image = pick_image(
        pool_dir / LEFT_POOL_DIR, rng, left_old_digest
    )
    right_image = pick_image(
        pool_dir / RIGHT_POOL_DIR, rng, right_old_digest
    )
    objects_replacement, obstacle_changes = randomize_obstacles(
        objects_payload, obstacle_pool_dir, rng
    )
    print(f"当前修改地图: {map_zip}")
    print(f"左路牌: {display_sign_name(left_image)}")
    print(f"右路牌: {display_sign_name(right_image)}")
    for source_laps, _folder_name, change in obstacle_changes:
        lap_numbers = "/".join(str(lap + 1) for lap in source_laps)
        if change is None:
            print(f"第{lap_numbers}圈: 未替换")
            continue
        source_map_name = str(change.get("sourceMap") or change.get("source", ""))
        source_map_stem = Path(source_map_name).stem
        source_map_stem = MAP_ENGLISH_STEMS.get(source_map_stem, source_map_stem)
        print(f"第{lap_numbers}圈: {source_map_stem}")
    print("第5圈: 不处理")

    replacements = {
        f"models/{args.left_model}": replace_glb_image(left_glb, left_image),
        f"models/{args.right_model}": replace_glb_image(right_glb, right_image),
    }
    if objects_replacement is not None:
        replacements["objects.json"] = objects_replacement
    if args.dry_run:
        print("Dry run: map ZIP was not modified.")
        return 0

    rewrite_map_zip(map_zip, replacements)
    print(f"Updated: {map_zip}")
    print("Reload the map scene for the new signs and obstacle parameters to appear.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, ValueError, KeyError, zipfile.BadZipFile) as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(2)
