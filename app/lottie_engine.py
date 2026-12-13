import copy
import gzip
import io
import json
import math
import re
import zipfile
from pathlib import Path

from app.config import MAX_ADMIN_ZIP_FILES, MAX_CHANNEL_UNPACKED_BYTES
from app.models import HEX_RE, TEXT_NAME_RE, GlyphContour, StickerSetRequest


def validate_lottie_dict(obj: object) -> dict:
    if not isinstance(obj, dict) or not isinstance(obj.get("layers"), list):
        raise ValueError("Файл не является корректной Lottie-анимацией")
    return obj


def read_zip_entry_limited(zf: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    with zf.open(name) as fp:
        data = fp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Файл внутри архива превышает лимит распаковки")
    return data


def _loads_lottie_json_bytes(raw_bytes: bytes) -> dict:
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
        raise ValueError("Некорректный JSON Lottie-файла") from e
    return validate_lottie_dict(obj)


def unpack_to_lottie_json(raw: bytes, filename: str) -> dict:
    if raw[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                unpacked = gz.read(MAX_CHANNEL_UNPACKED_BYTES + 1)
        except (OSError, EOFError) as e:
            raise ValueError("Повреждённый .tgs файл") from e
        if len(unpacked) > MAX_CHANNEL_UNPACKED_BYTES:
            raise ValueError("Распакованный .tgs слишком велик")
        return _loads_lottie_json_bytes(unpacked)

    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                total = sum(info.file_size for info in zf.infolist())
                if total > MAX_CHANNEL_UNPACKED_BYTES:
                    raise ValueError("Архив .lottie превышает лимит распаковки")
                target = None
                if "manifest.json" in zf.namelist():
                    try:
                        manifest_raw = read_zip_entry_limited(zf, "manifest.json", 256 * 1024)
                        manifest = json.loads(manifest_raw.decode("utf-8"))
                        anim_id = (manifest.get("animations") or [{}])[0].get("id")
                        for cand in (f"animations/{anim_id}.json", f"a/{anim_id}.json"):
                            if anim_id and cand in zf.namelist():
                                target = cand
                                break
                    except Exception:
                        pass
                if not target:
                    target = next((n for n in zf.namelist() if n.endswith(".json") and not n.endswith("manifest.json")), None)
                if not target:
                    raise ValueError("В .lottie не найден JSON")
                return _loads_lottie_json_bytes(read_zip_entry_limited(zf, target, MAX_CHANNEL_UNPACKED_BYTES))
        except zipfile.BadZipFile as e:
            raise ValueError("Повреждённый .lottie архив") from e

    if len(raw) > MAX_CHANNEL_UNPACKED_BYTES:
        raise ValueError("JSON слишком велик")
    return _loads_lottie_json_bytes(raw)


def extract_admin_zip_sync(raw_zip: bytes) -> list[dict]:
    out: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        entries = [
            n for n in sorted(zf.namelist())
            if not n.endswith("/") and not n.endswith("manifest.json") and n.lower().endswith((".json", ".tgs", ".lottie"))
        ]
        if len(entries) > MAX_ADMIN_ZIP_FILES:
            raise ValueError(f"В архиве слишком много файлов (макс. {MAX_ADMIN_ZIP_FILES})")
        for name in entries:
            raw = read_zip_entry_limited(zf, name, MAX_CHANNEL_UNPACKED_BYTES)
            lottie_obj = unpack_to_lottie_json(raw, name)
            out.append({"lottie": lottie_obj, "name": Path(name).name})
    return out


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def _rgba_to_hex(arr: object) -> str | None:
    if not isinstance(arr, list) or len(arr) < 3:
        return None
    try:
        return "#" + "".join(f"{round(_clamp01(arr[i]) * 255):02X}" for i in range(3))
    except Exception:
        return None


def _hex_to_rgb01(hex_str: str) -> list[float]:
    clean = hex_str.lstrip("#")
    return [
        int(clean[0:2], 16) / 255.0,
        int(clean[2:4], 16) / 255.0,
        int(clean[4:6], 16) / 255.0,
    ]


def _retime_keyframes(obj: object, ratio: float) -> None:
    if isinstance(obj, dict):
        if "t" in obj and isinstance(obj["t"], (int, float)) and ("s" in obj or "e" in obj or "h" in obj):
            obj["t"] = round(float(obj["t"]) * ratio, 1)
        for k, v in obj.items():
            if k in {"ip", "op"} and isinstance(v, (int, float)):
                obj[k] = round(float(v) * ratio, 1)
            elif isinstance(v, (dict, list)):
                _retime_keyframes(v, ratio)
    elif isinstance(obj, list):
        for item in obj:
            _retime_keyframes(item, ratio)


def _quantize_shape_data(sdata: dict) -> None:
    verts = sdata.get("v")
    if not isinstance(verts, list) or not verts:
        return
    max_abs = 0.0
    for pt in verts:
        if isinstance(pt, list) and len(pt) >= 2:
            max_abs = max(max_abs, abs(float(pt[0])), abs(float(pt[1])))
    if max_abs <= 35.0:
        return
    digits = 0 if max_abs > 80.0 else 1
    for key in ("v", "i", "o"):
        arr = sdata.get(key)
        if isinstance(arr, list):
            for pt in arr:
                if isinstance(pt, list) and len(pt) >= 2:
                    pt[0] = round(float(pt[0]), digits)
                    pt[1] = round(float(pt[1]), digits)


def _degrade_preview_shapes(items: object) -> None:
    if not isinstance(items, list):
        return
    for sh in items:
        if not isinstance(sh, dict):
            continue
        if sh.get("ty") == "gr":
            _degrade_preview_shapes(sh.get("it"))
        elif sh.get("ty") == "sh":
            ks = sh.get("ks") or {}
            k = ks.get("k")
            if isinstance(k, dict) and isinstance(k.get("v"), list):
                _quantize_shape_data(k)
            elif isinstance(k, list):
                for kf in k:
                    if isinstance(kf, dict):
                        for key in ("s", "e"):
                            arr = kf.get(key)
                            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                                _quantize_shape_data(arr[0])


def _get_referenced_asset_ids(data: dict) -> set[str]:
    used: set[str] = set()
    queue = list(data.get("layers") or [])
    asset_map = {a.get("id"): a for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("id")}
    while queue:
        layer = queue.pop(0)
        if isinstance(layer, dict) and layer.get("ty") == 0:
            ref_id = layer.get("refId")
            if ref_id and ref_id not in used:
                used.add(ref_id)
                asset = asset_map.get(ref_id)
                if asset and isinstance(asset.get("layers"), list):
                    queue.extend(asset["layers"])
    return used


def _collect_scopes(data: dict) -> list[dict]:
    used_ids = _get_referenced_asset_ids(data)
    w = float(data.get("w") or 512)
    h = float(data.get("h") or 512)
    scopes = [{"id": "root", "layers": data.get("layers") or [], "w": w, "h": h, "used": True}]
    for idx, a in enumerate(data.get("assets") or []):
        if isinstance(a, dict) and isinstance(a.get("layers"), list) and a["layers"]:
            aid = a.get("id") or f"asset_{idx}"
            scopes.append(
                {
                    "id": aid,
                    "layers": a["layers"],
                    "w": float(a.get("w") or w),
                    "h": float(a.get("h") or h),
                    "used": aid in used_ids,
                }
            )
    return scopes


def _walk_shapes(items: object, fn) -> None:
    if not isinstance(items, list):
        return
    for idx, sh in enumerate(items):
        if not isinstance(sh, dict):
            continue
        fn(sh, items, idx)
        if sh.get("ty") == "gr" and isinstance(sh.get("it"), list):
            _walk_shapes(sh["it"], fn)


def _walk_all_layers(data: dict, fn) -> None:
    for layer in data.get("layers") or []:
        if isinstance(layer, dict):
            fn(layer)
    for asset in data.get("assets") or []:
        if isinstance(asset, dict):
            for layer in asset.get("layers") or []:
                if isinstance(layer, dict):
                    fn(layer)


def _apply_shape_tr(pt: list[float], tr: dict | None) -> list[float]:
    if not tr:
        return pt
    ak = (tr.get("a") or {}).get("k")
    pk = (tr.get("p") or {}).get("k")
    sk = (tr.get("s") or {}).get("k")
    rk = (tr.get("r") or {}).get("k")
    a = ak if isinstance(ak, list) and ak and isinstance(ak[0], (int, float)) else [0.0, 0.0]
    p = pk if isinstance(pk, list) and pk and isinstance(pk[0], (int, float)) else [0.0, 0.0]
    s = sk if isinstance(sk, list) and sk and isinstance(sk[0], (int, float)) else [100.0, 100.0]
    r = float(rk) if isinstance(rk, (int, float)) else 0.0
    x = (pt[0] - float(a[0])) * (float(s[0]) / 100.0)
    y = (pt[1] - float(a[1])) * (float(s[1]) / 100.0)
    if r:
        rad = math.radians(r)
        c, sn = math.cos(rad), math.sin(rad)
        x, y = x * c - y * sn, x * sn + y * c
    return [x + float(p[0]), y + float(p[1])]


def _shapes_bounding_box(items: object, tr_stack: list[dict] | None = None, ignore_top_tr: bool = False) -> list[float] | None:
    if tr_stack is None:
        tr_stack = []
    if not isinstance(items, list):
        return None
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")

    def add_pt(raw_pt: object) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if not isinstance(raw_pt, list) or len(raw_pt) < 2 or not isinstance(raw_pt[0], (int, float)):
            return
        pt = [float(raw_pt[0]), float(raw_pt[1])]
        for tr in reversed(tr_stack):
            pt = _apply_shape_tr(pt, tr)
        min_x = min(min_x, pt[0])
        max_x = max(max_x, pt[0])
        min_y = min(min_y, pt[1])
        max_y = max(max_y, pt[1])

    local_tr = None if ignore_top_tr else next((s for s in items if isinstance(s, dict) and s.get("ty") == "tr"), None)
    next_stack = [*tr_stack, local_tr] if local_tr else tr_stack

    for s in items:
        if not isinstance(s, dict):
            continue
        sty = s.get("ty")
        if sty == "gr":
            b = _shapes_bounding_box(s.get("it"), next_stack, False)
            if b:
                min_x = min(min_x, b[0])
                min_y = min(min_y, b[1])
                max_x = max(max_x, b[2])
                max_y = max(max_y, b[3])
        elif sty == "sh":
            k = (s.get("ks") or {}).get("k")
            pts = None
            if isinstance(k, dict):
                pts = k.get("v")
            elif isinstance(k, list) and k and isinstance(k[0], dict):
                s0 = (k[0].get("s") or [None])[0]
                if isinstance(s0, dict):
                    pts = s0.get("v")
            if isinstance(pts, list):
                for pt in pts:
                    add_pt(pt)
        elif sty in {"rc", "el"}:
            pk = (s.get("p") or {}).get("k")
            sk = (s.get("s") or {}).get("k")
            p = pk if isinstance(pk, list) and len(pk) >= 2 else [0.0, 0.0]
            sz = sk if isinstance(sk, list) and len(sk) >= 2 else [100.0, 100.0]
            add_pt([float(p[0]) - float(sz[0]) / 2.0, float(p[1]) - float(sz[1]) / 2.0])
            add_pt([float(p[0]) + float(sz[0]) / 2.0, float(p[1]) + float(sz[1]) / 2.0])

    if min_x == float("inf"):
        return None
    return [min_x, min_y, max_x, max_y]


def _analyze_shape_tree(items: object, ignore_top_tr: bool = False) -> tuple[int, str]:
    sh_count = 0
    static_sh_count = 0
    anim_sh_count = 0
    has_thick_stroke = False
    has_gradient = False
    max_scale = 100.0
    first_fill = ""

    def inspect(s: dict, _items, _idx) -> None:
        nonlocal sh_count, static_sh_count, anim_sh_count, has_thick_stroke, has_gradient, max_scale, first_fill
        sty = s.get("ty")
        if sty == "sh":
            sh_count += 1
            if (s.get("ks") or {}).get("a") == 1:
                anim_sh_count += 1
            else:
                static_sh_count += 1
        elif sty in {"st", "gs"}:
            w = s.get("w") or {}
            wk = w.get("k")
            if (isinstance(wk, (int, float)) and wk >= 6) or w.get("a") == 1:
                has_thick_stroke = True
        elif sty == "gf":
            has_gradient = True
        elif sty == "fl" and not first_fill:
            ck = (s.get("c") or {}).get("k")
            if isinstance(ck, list) and ck and isinstance(ck[0], (int, float)):
                first_fill = _rgba_to_hex(ck) or ""
        elif sty == "tr":
            sk = (s.get("s") or {}).get("k")
            if isinstance(sk, list) and sk and isinstance(sk[0], (int, float)):
                s1 = float(sk[1]) if len(sk) > 1 and isinstance(sk[1], (int, float)) else 100.0
                max_scale = max(max_scale, abs(float(sk[0])), abs(s1))

    _walk_shapes(items, inspect)

    box = _shapes_bounding_box(items, [], ignore_top_tr)
    box_w = max(1.0, box[2] - box[0]) if box else 0.0
    box_h = max(1.0, box[3] - box[1]) if box else 0.0
    aspect = (box_w / box_h) if box_h > 0 else 1.0

    score = 0
    if static_sh_count >= 3 and anim_sh_count == 0:
        score += 45
    if static_sh_count >= 4 and anim_sh_count == 0:
        score += 20
    if aspect >= 1.6 and box_w >= 40:
        score += 40
    if aspect >= 2.3 and box_w >= 60:
        score += 20
    if max_scale >= 220 and static_sh_count >= 2:
        score += 35
    if has_thick_stroke:
        score -= 30
    if has_gradient:
        score -= 25
    if anim_sh_count > 0:
        score -= 45

    fp = f"sh:{sh_count}|st:{1 if has_thick_stroke else 0}|gf:{1 if has_gradient else 0}|c:{first_fill}"
    return score, fp


def _list_candidate_targets(data: dict) -> list[dict]:
    out = []
    for scope in _collect_scopes(data):
        scope_bonus = 20 if scope["used"] else 0
        for idx, layer in enumerate(scope["layers"]):
            if not isinstance(layer, dict):
                continue
            nm = str(layer.get("nm") or "")
            ty = layer.get("ty")
            txt = ""
            if ty == 5:
                try:
                    txt = str(layer["t"]["d"]["k"][0]["s"].get("t") or "")
                except Exception:
                    txt = ""
            is_emc_text = "emc" in txt.lower()
            is_emc_name = bool(TEXT_NAME_RE.search(nm))

            if ty == 5:
                score = (200 if is_emc_text else 0) + (110 if is_emc_name else 0) + 80 + scope_bonus
                out.append(
                    {
                        "kind": "layer",
                        "scopeId": scope["id"],
                        "layerIndex": idx,
                        "path": [],
                        "score": score,
                        "fingerprint": f"T5|{txt.strip().lower()}",
                    }
                )
            elif ty == 4 and isinstance(layer.get("shapes"), list) and layer["shapes"]:
                shape_score, fp = _analyze_shape_tree(layer["shapes"], False)
                allow_shape_score = len(layer["shapes"]) == 1
                score = (110 if is_emc_name else 0) + (shape_score if allow_shape_score else 0) + 5 + scope_bonus
                out.append(
                    {
                        "kind": "layer",
                        "scopeId": scope["id"],
                        "layerIndex": idx,
                        "path": [],
                        "score": score,
                        "fingerprint": f"L4|{fp}",
                    }
                )

            if ty == 4:
                def scan_groups(items: object, path: list[int]) -> None:
                    if not isinstance(items, list):
                        return
                    for s_idx, sh in enumerate(items):
                        if not isinstance(sh, dict) or sh.get("ty") != "gr":
                            continue
                        cur_path = [*path, s_idx]
                        g_nm = str(sh.get("nm") or "")
                        it = sh.get("it") or []
                        has_geom = isinstance(it, list) and any(isinstance(x, dict) and x.get("ty") in {"sh", "rc", "el"} for x in it)
                        is_text_group = bool(re.search(r"textgroup|\bemc\b|emc", g_nm, re.IGNORECASE))
                        is_text_like = bool(re.search(r"text|txt|word|label", g_nm, re.IGNORECASE))
                        is_nested_single = len(path) == 0 and len(items) == 1
                        if not is_nested_single and (has_geom or is_text_group or is_text_like):
                            g_score, g_fp = _analyze_shape_tree(it, True)
                            score = (160 if is_text_group else 100 if is_text_like else g_score) + scope_bonus
                            out.append(
                                {
                                    "kind": "group",
                                    "scopeId": scope["id"],
                                    "layerIndex": idx,
                                    "path": cur_path,
                                    "score": score,
                                    "fingerprint": f"GR|{g_fp}",
                                }
                            )
                        scan_groups(it, cur_path)

                scan_groups(layer.get("shapes"), [])
    return out


def _find_split_emc_group(data: dict) -> dict | None:
    for scope in _collect_scopes(data):
        by_letter: dict[str, int | None] = {"e": None, "m": None, "c": None}
        for idx, layer in enumerate(scope["layers"]):
            if not isinstance(layer, dict):
                continue
            nm = str(layer.get("nm") or "").strip().lower()
            txt = ""
            if layer.get("ty") == 5:
                try:
                    txt = str(layer["t"]["d"]["k"][0]["s"].get("t") or "").strip().lower()
                except Exception:
                    txt = ""
            for ch in ("e", "m", "c"):
                if (nm == ch or txt == ch) and by_letter[ch] is None:
                    by_letter[ch] = idx
        if all(by_letter[ch] is not None for ch in ("e", "m", "c")):
            return {"scopeId": scope["id"], "indices": [by_letter["e"], by_letter["m"], by_letter["c"]]}
    return None


def _resolve_targets(data: dict) -> dict | None:
    candidates = _list_candidate_targets(data)
    sorted_c = sorted(candidates, key=lambda c: c["score"], reverse=True)
    best = sorted_c[0] if sorted_c else None
    if best and best["score"] >= 80:
        siblings = [c for c in sorted_c if c["score"] >= 80 and c["kind"] == best["kind"] and c["fingerprint"] == best["fingerprint"]]
        return {"mode": "multi", "targets": siblings or [best]}
    split = _find_split_emc_group(data)
    if split:
        return {"mode": "split", "split": split}
    if best:
        return {"mode": "multi", "targets": [best]}
    return None


def _get_group_by_path(layer: dict, path: list[int]) -> dict | None:
    cur = layer.get("shapes")
    node = None
    for idx in path:
        if not isinstance(cur, list) or idx >= len(cur):
            return None
        node = cur[idx]
        if not isinstance(node, dict):
            return None
        cur = node.get("it")
    return node


def _find_first_paint(items: object) -> tuple[dict | None, dict | None]:
    fill = None
    stroke = None

    def inspect(s: dict, _items, _idx) -> None:
        nonlocal fill, stroke
        if fill is None and s.get("ty") in {"fl", "gf"}:
            fill = copy.deepcopy(s)
        if stroke is None and s.get("ty") in {"st", "gs"}:
            stroke = copy.deepcopy(s)

    _walk_shapes(items, inspect)
    return fill, stroke


def _compute_multi_target_box(layer: dict, target: dict, scope: dict) -> list[float] | None:
    if target["kind"] == "group":
        grp = _get_group_by_path(layer, target["path"])
        if grp:
            return _shapes_bounding_box(grp.get("it"), [], True) or [-88.0, -22.0, 88.0, 22.0]
        return None
    if layer.get("ty") == 5:
        doc = ((layer.get("t") or {}).get("d") or {}).get("k") or [{}]
        s0 = doc[0].get("s") or {} if doc and isinstance(doc[0], dict) else {}
        fs = float(s0.get("s") or round(scope["h"] * 0.16))
        est_w = max(fs * 2.5, scope["w"] * 0.65)
        return [-est_w / 2.0, -fs * 0.75, est_w / 2.0, fs * 0.15]
    if layer.get("ty") == 4:
        return _shapes_bounding_box(layer.get("shapes")) or [
            -scope["w"] * 0.35, -scope["h"] * 0.15, scope["w"] * 0.35, scope["h"] * 0.15
        ]
    return None


def _build_target_descriptor(orig: dict) -> dict:
    orig_w = float(orig.get("w") or 512)
    orig_h = float(orig.get("h") or 512)
    resolved = _resolve_targets(orig)
    if not resolved:
        return {"origW": orig_w, "origH": orig_h, "mode": "none", "targets": []}
    scopes = _collect_scopes(orig)
    if resolved["mode"] == "multi":
        targets = []
        for t in resolved["targets"]:
            scope = next((s for s in scopes if s["id"] == t["scopeId"]), None)
            if not scope or t["layerIndex"] >= len(scope["layers"]):
                continue
            layer = scope["layers"][t["layerIndex"]]
            box = _compute_multi_target_box(layer, t, scope)
            targets.append({
                "kind": t["kind"],
                "scopeId": t["scopeId"],
                "layerIndex": t["layerIndex"],
                "path": t["path"],
                "box": [round(float(x), 2) for x in box] if box else None,
            })
        return {"origW": orig_w, "origH": orig_h, "mode": "multi", "targets": targets}
    return {"origW": orig_w, "origH": orig_h, "mode": "split", "split": resolved["split"], "targets": []}


def make_preview_lottie(orig: dict) -> dict:
    target_desc = _build_target_descriptor(orig)
    data = copy.deepcopy(orig)
    data.pop("tgs", None)

    orig_w = float(data.get("w") or 512)
    orig_h = float(data.get("h") or 512)
    prev_w = 160
    prev_h = max(64, round(orig_h * (prev_w / orig_w)))
    scale_pct = round((prev_w / orig_w) * 100.0, 4)

    orig_fr = float(data.get("fr") or 60)
    if orig_fr <= 0:
        orig_fr = 60.0
    prev_fr = 18.0
    t_ratio = prev_fr / orig_fr

    _retime_keyframes(data, t_ratio)
    data["fr"] = prev_fr
    data["w"] = prev_w
    data["h"] = prev_h

    for layer in data.get("layers") or []:
        if isinstance(layer, dict):
            _degrade_preview_shapes(layer.get("shapes"))
    for asset in data.get("assets") or []:
        if isinstance(asset, dict):
            for layer in asset.get("layers") or []:
                if isinstance(layer, dict):
                    _degrade_preview_shapes(layer.get("shapes"))

    layers = data.setdefault("layers", [])
    max_ind = 0
    for layer in layers:
        if isinstance(layer, dict):
            max_ind = max(max_ind, int(layer.get("ind") or 0))

    scale_ind = max_ind + 1
    for layer in layers:
        if isinstance(layer, dict) and layer.get("parent") is None:
            layer["parent"] = scale_ind

    ip = data.get("ip", 0)
    op = data.get("op", 60)
    layers.append(
        {
            "ddd": 0,
            "ind": scale_ind,
            "ty": 3,
            "nm": "_prev_scale",
            "sr": 1,
            "ip": ip,
            "op": op,
            "st": 0,
            "bm": 0,
            "ks": {
                "o": {"a": 0, "k": 100},
                "r": {"a": 0, "k": 0},
                "p": {"a": 0, "k": [0, 0, 0]},
                "a": {"a": 0, "k": [0, 0, 0]},
                "s": {"a": 0, "k": [scale_pct, scale_pct, 100]},
            },
        }
    )
    data["_stixy_targets"] = target_desc
    return data


def _replace_color_prop(c: dict | None, color_map: dict[str, str]) -> None:
    if not isinstance(c, dict) or c.get("k") is None:
        return

    def apply_vec(vec: list) -> list:
        old_hex = _rgba_to_hex(vec)
        new_hex = color_map.get(old_hex) if old_hex else None
        if not new_hex or not HEX_RE.match(new_hex):
            return vec
        rgb = _hex_to_rgb01(new_hex)
        return [*rgb, vec[3]] if len(vec) >= 4 else [*rgb, 1]

    k = c["k"]
    if isinstance(k, list) and k and isinstance(k[0], (int, float)):
        c["k"] = apply_vec(k)
    elif isinstance(k, list):
        for kf in k:
            if isinstance(kf, dict):
                if isinstance(kf.get("s"), list):
                    kf["s"] = apply_vec(kf["s"])
                if isinstance(kf.get("e"), list):
                    kf["e"] = apply_vec(kf["e"])


def _fit_contours_to_box(raw_glyphs: list[GlyphContour], raw_bounds: list[float], box: list[float], text_scale: float) -> list[dict]:
    min_x, min_y, max_x, max_y = box
    box_w = max(20.0, max_x - min_x)
    box_h = max(16.0, max_y - min_y)
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0

    bx1, by1, bx2, by2 = [float(x) for x in raw_bounds]
    tw = max(1.0, bx2 - bx1)
    th = max(1.0, by2 - by1)
    tcx = (bx1 + bx2) / 2.0
    tcy = (by1 + by2) / 2.0

    fit_scale = min(box_h / th, box_w / tw) * text_scale
    contours = []
    for g in raw_glyphs:
        n = min(len(g.v), len(g.i), len(g.o))
        if n < 2:
            continue
        v = [[round(cx + (float(g.v[k][0]) - tcx) * fit_scale, 2), round(cy + (float(g.v[k][1]) - tcy) * fit_scale, 2)] for k in range(n) if len(g.v[k]) >= 2]
        i_pts = [[round(float(g.i[k][0]) * fit_scale, 2), round(float(g.i[k][1]) * fit_scale, 2)] for k in range(n) if len(g.i[k]) >= 2]
        o_pts = [[round(float(g.o[k][0]) * fit_scale, 2), round(float(g.o[k][1]) * fit_scale, 2)] for k in range(n) if len(g.o[k]) >= 2]
        if len(v) == len(i_pts) == len(o_pts) and len(v) >= 2:
            contours.append({"c": bool(g.c), "v": v, "i": i_pts, "o": o_pts})
    return contours


def build_edited_lottie_server(raw_data: dict, req: StickerSetRequest) -> dict:
    data = copy.deepcopy(raw_data)
    w = float(data.get("w") or 512)
    h = float(data.get("h") or 512)
    protected_ids: set[int] = set()

    clean_map = {k.upper(): v.upper() for k, v in req.colorMap.items() if HEX_RE.match(k) and HEX_RE.match(v)}
    text_fill = req.textFill.upper() if HEX_RE.match(req.textFill) else "#FFFFFF"
    text_stroke = req.textStroke.upper() if HEX_RE.match(req.textStroke) else "#000000"
    has_text = bool(req.text.strip()) and bool(req.rawGlyphs)

    def build_text_items(box: list[float], orig_fill: dict | None, orig_stroke: dict | None, orig_tr: dict | None) -> list[dict]:
        contours = _fit_contours_to_box(req.rawGlyphs, req.rawBounds, box, req.textScale)
        fill_node = orig_fill or {"ty": "fl", "nm": "Fill", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [1, 1, 1, 1]}, "r": 1}
        stroke_node = orig_stroke

        if req.textColorOn:
            fr, fg, fb = _hex_to_rgb01(text_fill)
            fill_node = {"ty": "fl", "nm": "Text Fill", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [round(fr, 3), round(fg, 3), round(fb, 3), 1]}, "r": 1}
            if req.textStrokeWidth > 0:
                sr, sg, sb = _hex_to_rgb01(text_stroke)
                stroke_node = {
                    "ty": "st", "nm": "Text Stroke", "lc": 2, "lj": 2, "ml": 4,
                    "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": req.textStrokeWidth},
                    "c": {"a": 0, "k": [round(sr, 3), round(sg, 3), round(sb, 3), 1]},
                }
            else:
                stroke_node = None

        tr_node = orig_tr or {
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100}, "sk": {"a": 0, "k": 0}, "sa": {"a": 0, "k": 0},
        }
        items = [{"ty": "sh", "nm": f"Glyph {idx + 1}", "d": 1, "ks": {"a": 0, "k": c}} for idx, c in enumerate(contours)]
        items.append(fill_node)
        if stroke_node:
            items.append(stroke_node)
        items.append(tr_node)
        return items

    resolved = _resolve_targets(data)
    scopes = _collect_scopes(data)

    if resolved and resolved["mode"] == "multi":
        for target in resolved["targets"]:
            scope = next((s for s in scopes if s["id"] == target["scopeId"]), None)
            if not scope or target["layerIndex"] >= len(scope["layers"]):
                continue
            layer = scope["layers"][target["layerIndex"]]
            if target["kind"] == "group":
                grp = _get_group_by_path(layer, target["path"])
                if grp:
                    protected_ids.add(id(grp))
                    if has_text:
                        box = _compute_multi_target_box(layer, target, scope) or [-88.0, -22.0, 88.0, 22.0]
                        fill, stroke = _find_first_paint(grp.get("it"))
                        orig_tr = next((s for s in (grp.get("it") or []) if isinstance(s, dict) and s.get("ty") == "tr"), None)
                        grp["it"] = build_text_items(box, fill, stroke, orig_tr)
            elif layer.get("ty") == 5:
                protected_ids.add(id(layer))
                if has_text:
                    doc = ((layer.get("t") or {}).get("d") or {}).get("k") or [{}]
                    s0 = doc[0].get("s") or {} if doc and isinstance(doc[0], dict) else {}
                    box = _compute_multi_target_box(layer, target, scope) or [-scope["w"] * 0.35, -scope["h"] * 0.15, scope["w"] * 0.35, scope["h"] * 0.15]
                    fc = s0.get("fc")
                    sc = s0.get("sc")
                    sw = s0.get("sw")
                    orig_fill = {"ty": "fl", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [*fc[:3], 1]}, "r": 1} if fc else None
                    orig_stroke = {"ty": "st", "lc": 2, "lj": 2, "ml": 4, "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": sw}, "c": {"a": 0, "k": [*sc[:3], 1]}} if (sc and sw) else None
                    layer["ty"] = 4
                    layer.pop("t", None)
                    layer["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, orig_fill, orig_stroke, None)}]
                elif req.text.strip():
                    for kf in (((layer.get("t") or {}).get("d") or {}).get("k") or []):
                        if isinstance(kf, dict) and isinstance(kf.get("s"), dict):
                            kf["s"]["t"] = req.text
            elif layer.get("ty") == 4:
                protected_ids.add(id(layer))
                if has_text:
                    box = _compute_multi_target_box(layer, target, scope) or [-scope["w"] * 0.35, -scope["h"] * 0.15, scope["w"] * 0.35, scope["h"] * 0.15]
                    fill, stroke = _find_first_paint(layer.get("shapes"))
                    layer["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, fill, stroke, None)}]
    elif resolved and resolved["mode"] == "split" and has_text:
        split = resolved["split"]
        scope = next((s for s in scopes if s["id"] == split["scopeId"]), None)
        if scope:
            i_e, i_m, i_c = split["indices"]
            l_m = scope["layers"][i_m]
            protected_ids.add(id(l_m))

            def pos_of(layer: dict) -> list[float]:
                pk = ((layer.get("ks") or {}).get("p") or {}).get("k")
                if isinstance(pk, list) and len(pk) >= 2 and isinstance(pk[0], (int, float)):
                    return [float(pk[0]), float(pk[1])]
                return [scope["w"] / 2.0, scope["h"] / 2.0]

            p_e, p_m, p_c = pos_of(scope["layers"][i_e]), pos_of(l_m), pos_of(scope["layers"][i_c])
            span_w = max(80.0, abs(p_c[0] - p_e[0]) * 1.45)
            local_b = _shapes_bounding_box(l_m.get("shapes")) or [-40.0, -40.0, 40.0, 40.0]
            box = [-span_w / 2.0, local_b[1], span_w / 2.0, local_b[3]]
            fill, stroke = _find_first_paint(l_m.get("shapes"))
            scope["layers"][i_e]["hd"] = True
            scope["layers"][i_c]["hd"] = True
            l_m["ty"] = 4
            l_m.pop("t", None)
            pk_m = ((l_m.get("ks") or {}).get("p") or {}).get("k")
            if isinstance(pk_m, list):
                l_m["ks"]["p"]["k"] = [(p_e[0] + p_c[0]) / 2.0, p_m[1], 0]
            l_m["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, fill, stroke, None)}]

    def apply_to_shapes(shapes: object) -> None:
        if not isinstance(shapes, list):
            return
        for sh in shapes:
            if not isinstance(sh, dict):
                continue
            if sh.get("ty") == "gr":
                if id(sh) in protected_ids and req.textColorOn:
                    continue
                apply_to_shapes(sh.get("it"))
            elif sh.get("ty") in {"fl", "st"}:
                _replace_color_prop(sh.get("c"), clean_map)

    def apply_layer(layer: dict) -> None:
        if id(layer) in protected_ids and req.textColorOn:
            return
        apply_to_shapes(layer.get("shapes"))

    _walk_all_layers(data, apply_layer)

    if req.offsetX or req.offsetY or req.scale != 1.0 or req.rotation:
        layers = data.setdefault("layers", [])
        max_ind = max((int(layer.get("ind") or 0) for layer in layers if isinstance(layer, dict)), default=0)
        null_ind = max_ind + 1
        for layer in layers:
            if isinstance(layer, dict) and layer.get("parent") is None:
                layer["parent"] = null_ind
        layers.append(
            {
                "ddd": 0,
                "ind": null_ind,
                "ty": 3,
                "nm": "_editor_transform",
                "sr": 1,
                "ip": data.get("ip", 0),
                "op": data.get("op", 180),
                "st": 0,
                "bm": 0,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": req.rotation},
                    "p": {"a": 0, "k": [w / 2.0 + req.offsetX, h / 2.0 + req.offsetY, 0]},
                    "a": {"a": 0, "k": [w / 2.0, h / 2.0, 0]},
                    "s": {"a": 0, "k": [req.scale * 100.0, req.scale * 100.0, 100]},
                },
            }
        )

    data["tgs"] = 1
    return data


def build_tgs_bytes_sync(orig_path: Path, req: StickerSetRequest) -> bytes:
    orig_json = json.loads(orig_path.read_text("utf-8"))
    edited_json = build_edited_lottie_server(orig_json, req)
    return gzip.compress(json.dumps(edited_json, separators=(",", ":")).encode("utf-8"), compresslevel=9)
