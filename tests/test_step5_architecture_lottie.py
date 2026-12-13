import ast
import gzip
import importlib
import json
import os
import subprocess
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_SECRET")
os.environ.setdefault("PROXY_SECRET", "super_proxy_secret_value")

ROOT = Path(__file__).resolve().parent.parent


def _golden_ty5_template(w: int = 400, h: int = 300) -> dict:
    return {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 120,
        "w": w,
        "h": h,
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 5,
                "nm": "TextLayer",
                "sr": 1,
                "ip": 0,
                "op": 120,
                "st": 0,
                "t": {"d": {"k": [{"s": {"t": "EMC", "s": 64, "fc": [1, 1, 1]}, "t": 0}]}},
                "ks": {"p": {"a": 0, "k": [w / 2, h / 2, 0]}},
            }
        ],
    }


def _golden_group_template() -> dict:
    return {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 120,
        "w": 512,
        "h": 512,
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "Sticker",
                "sr": 1,
                "ip": 0,
                "op": 120,
                "st": 0,
                "shapes": [
                    {
                        "ty": "gr",
                        "nm": "TextGroup",
                        "it": [
                            {"ty": "sh", "ks": {"a": 0, "k": {"c": True, "v": [[-90, -25], [90, -25], [90, 25], [-90, 25]], "i": [[0, 0]] * 4, "o": [[0, 0]] * 4}}},
                            {"ty": "fl", "c": {"a": 0, "k": [0.2, 0.4, 0.8, 1]}},
                            {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}},
                        ],
                    },
                    {
                        "ty": "gr",
                        "nm": "BgShape",
                        "it": [
                            {"ty": "rc", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [200, 200]}},
                            {"ty": "fl", "c": {"a": 0, "k": [1, 0, 0, 1]}},
                        ],
                    },
                ],
            }
        ],
    }


def _golden_split_emc_template() -> dict:
    return {
        "v": "5.7.4",
        "fr": 60,
        "ip": 0,
        "op": 120,
        "w": 512,
        "h": 512,
        "layers": [
            {"ddd": 0, "ind": 1, "ty": 4, "nm": "e", "ks": {"p": {"a": 0, "k": [150, 256, 0]}}, "shapes": [{"ty": "rc", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [40, 40]}}]},
            {"ddd": 0, "ind": 2, "ty": 4, "nm": "m", "ks": {"p": {"a": 0, "k": [256, 256, 0]}}, "shapes": [{"ty": "rc", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [40, 40]}}, {"ty": "fl", "c": {"a": 0, "k": [1, 1, 1, 1]}}]},
            {"ddd": 0, "ind": 3, "ty": 4, "nm": "c", "ks": {"p": {"a": 0, "k": [362, 256, 0]}}, "shapes": [{"ty": "rc", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [40, 40]}}]},
        ],
    }


def test_modular_package_structure_and_dockerfile():
    required_modules = [
        "app.config",
        "app.models",
        "app.security",
        "app.lottie_engine",
        "app.telegram_client",
        "app.repositories.base",
        "app.repositories.supabase",
        "app.repositories.sqlite",
        "app.billing",
        "app.catalog_sync",
        "app.bot_handlers",
        "app.api",
    ]
    for mod in required_modules:
        importlib.import_module(mod)

    main_lines = (ROOT / "main.py").read_text("utf-8").splitlines()
    assert len(main_lines) <= 160, f"main.py still monolithic ({len(main_lines)} lines)"

    dockerfile = (ROOT / "Dockerfile").read_text("utf-8")
    assert "COPY --chown=appuser:appuser app ./app" in dockerfile


def test_no_print_or_assert_in_runtime_code():
    py_files = [ROOT / "main.py", *(ROOT / "app").rglob("*.py")]
    for path in py_files:
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"Found assert in {path}:{node.lineno}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"Found print() in {path}:{node.lineno}"


def test_dead_ui_elements_removed():
    html = (ROOT / "index.html").read_text("utf-8")
    css = (ROOT / "styles" / "style.css").read_text("utf-8")
    assert "sizeWarning" not in html
    assert "size-warning" not in css


def test_preview_embeds_target_descriptor_and_server_builds_golden_tgs():
    from app.lottie_engine import build_edited_lottie_server, make_preview_lottie
    from app.models import GlyphContour, StickerSetRequest

    glyphs = [GlyphContour(c=True, v=[[0, 0], [50, 0], [50, -50]], i=[[0, 0]] * 3, o=[[0, 0]] * 3)]
    for name, tmpl in [
        ("ty5", _golden_ty5_template(400, 300)),
        ("group", _golden_group_template()),
        ("split", _golden_split_emc_template()),
    ]:
        prev = make_preview_lottie(tmpl)
        assert "_stixy_targets" in prev, f"Missing _stixy_targets in {name} preview"
        assert prev["_stixy_targets"]["origW"] == tmpl["w"]
        assert prev["_stixy_targets"]["origH"] == tmpl["h"]

        req = StickerSetRequest(
            itemId="tmpl_1",
            packName="golden_pack",
            colorMap={"#FF0000": "#00FF00"},
            text="NICK",
            rawGlyphs=glyphs,
            textColorOn=True,
            textFill="#112233",
            offsetX=10.0,
        )
        edited = build_edited_lottie_server(tmpl, req)
        assert edited["tgs"] == 1
        tgs_bytes = gzip.compress(json.dumps(edited, separators=(",", ":")).encode("utf-8"), compresslevel=9)
        assert len(tgs_bytes) <= 65_536


def test_frontend_and_backend_agree_on_non_512_ty5_box_via_target_descriptor():
    from app.lottie_engine import make_preview_lottie

    tmpl = _golden_ty5_template(400, 300)
    prev = make_preview_lottie(tmpl)
    app_js_src = (ROOT / "js" / "app.js").read_text("utf-8")
    assert "_stixy_targets" in app_js_src

    # Verify JS uses _stixy_targets when building preview in Node
    script = f"""
    const fs = require('fs');
    const vm = require('vm');
    const code = fs.readFileSync({json.dumps(str(ROOT / "js" / "app.js"))}, 'utf8')
        .replace('init();', '');
    const noopEl = new Proxy({{}}, {{
        get: (t, k) => {{
            if (k === 'classList') return {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }};
            if (k === 'querySelectorAll') return () => [];
            if (k === 'querySelector') return () => noopEl;
            if (k === 'addEventListener' || k === 'setAttribute' || k === 'replaceChildren' || k === 'append') return () => {{}};
            if (k === 'closest') return () => null;
            if (k === 'style') return {{}};
            if (k === 'dataset') return {{}};
            return noopEl;
        }},
        set: () => true
    }});
    const sandbox = {{
        window: {{ Telegram: null }},
        document: {{ querySelector: () => noopEl, querySelectorAll: () => [], createElement: () => noopEl, head: noopEl }},
        requestAnimationFrame: () => {{}},
        setTimeout, clearTimeout, Math, Number, String, Array, Object, JSON, Map, Set, WeakSet, Promise, Error,
    }};
    vm.runInNewContext(code, sandbox);
    const prev = {json.dumps(prev)};
    const t = sandbox.resolvePreviewTargets(prev);
    console.log(JSON.stringify(t));
    """
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    js_targets = json.loads(proc.stdout.strip())
    assert js_targets["mode"] == prev["_stixy_targets"]["mode"]
    assert js_targets["targets"][0]["box"] == prev["_stixy_targets"]["targets"][0]["box"]
