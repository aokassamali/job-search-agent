"""The shared shell, local assets and client-only behavior of the site theme."""

import json
import re
import shutil
import subprocess

import pytest

from jobagent import review_web as web
from test_reviews import config
from test_site import PAGES, TEST_KEY, client, protected


NAMES = ("Black Cloud, Red Fire", "Yellow Sand, Desolate Dusk", "White Snow, Ice Cold",
         "Rosy Cheeks, Gray Hair", "Golden Child, Crimson Blood", "Unfinished")
LAYERS = "smoke fire occ skin hair light flame bloom blush line".split()
FONTS = {f"/fonts/alegreya-{subset}-wght-normal.woff2" for subset in ("latin", "latin-ext")}
# Generated one-pixel images, lossless, lossy and lossy with an alpha channel.
PIXELS = tuple(bytes.fromhex(raw) for raw in (
    "524946461a000000574542505650384c0e0000002f00000010071011650c4444ff03",
    "52494646240000005745425056503820180000003001009d012a0100010002003425a400037000fefbfd5000",
    "524946464000000057454250565038580a00000010000000000000000000414c504802000000008c"
    "56503820180000003001009d012a0100010002003425a400037000fefbfd5000",
))


def artwork(folder):
    folder.mkdir()
    for i, name in enumerate(LAYERS):
        (folder / f"{name}.webp").write_bytes(PIXELS[i % len(PIXELS)])


@pytest.mark.parametrize("with_art", [False, True])
def test_all_page_assets_are_served_locally(database, config, with_art):
    if with_art:
        artwork(database.parent / "site-art")
    with client(database, config) as http:
        http.headers.clear()
        scripts, styles, resources = set(), set(), set()
        for path in PAGES:
            page = http.get(path)
            assert page.status_code == 200
            protected(page)
            assert "font-src 'self'" in page.headers["content-security-policy"].split("; ")
            assert '<html lang="en" data-ch="1">' in page.text
            assert 'id="access"' in page.text and 'class="color-picker"' in page.text
            assert 'aria-expanded="false" aria-controls="color-menu"' in page.text
            assert ('class="scene" aria-hidden="true"' in page.text) == with_art
            assert ('href="/art.css"' in page.text) == with_art
            assert not re.search(r"<style| style=|<script(?![^>]+src=)| on\w+=", page.text)
            menu = page.text.split('id="color-menu"', 1)[1]
            assert re.findall(r'value="(\d)">([^<]+)</button>', menu) == list(zip("123456", NAMES))
            scripts.update(re.findall(r'<script[^>]* src="([^"]+)"', page.text))
            styles.update(re.findall(r'<link rel="stylesheet" href="([^"]+)"', page.text))
            assert not re.search(r'(?:src|href)="(?:https?:)?//', page.text)
        for path in scripts | styles:
            assert path.startswith("/") and not path.startswith("//")
            response = http.get(path)
            assert response.status_code == 200
            protected(response)
            if path in styles:
                assert response.headers["content-type"].startswith("text/css")
                assert "@import" not in response.text
                resources.update(re.findall(r'url\(["\']?([^"\')]+)', response.text))
            else:
                assert response.headers["content-type"].startswith("text/javascript")
        images = {f"/art/{name}.webp" for name in LAYERS} if with_art else set()
        assert resources == FONTS | images
        for path in resources:
            response = http.get(path)
            assert response.status_code == 200
            protected(response)
            if path in images:
                assert response.headers["content-type"] == "image/webp"
                assert response.content in PIXELS
            else:
                assert response.headers["content-type"] == "font/woff2"
                assert response.content.startswith(b"wOF2")
        if with_art:
            assert "pointer-events: none" in http.get("/art.css").text
        else:
            assert http.get("/art.css").status_code == http.get("/art/fire.webp").status_code == 404


def test_artwork_only_serves_exact_names(database, config):
    folder = database.parent / "site-art"
    artwork(folder)
    (folder / "extra.webp").write_bytes(PIXELS[0])
    with client(database, config) as http:
        for path in ("/art/extra.webp", "/art/fire.png", "/art/%2e%2e/site.css",
                     "/art/..%2ffire.webp", "/art/%2E%2E%5Cfire.webp", "/art/fire.webp?more"):
            assert http.get(path).status_code == 404
        assert http.get("/art/fire.webp", headers={"Host": "localhost"}).status_code == 404
        assert http.get("/art/fire.webp", headers={"Origin": "null"}).status_code == 404


def test_explicit_demo_folder(database, config):
    folder = database.parent / "preview"
    artwork(folder)
    with web.SiteServer(database, config, web.Access(0, TEST_KEY), demo=True, art_dir=folder) as server:
        assert server.assets["/art/smoke.webp"] == (PIXELS[0], "image/webp")
        assert all(b'/art.css' in server.assets[path][0] for path in PAGES)


@pytest.mark.parametrize("failure", ["missing", "oversized", "disguised", "truncated", "bad-frame", "symlink"])
def test_incomplete_or_invalid_art_is_entirely_absent(tmp_path, failure):
    folder = tmp_path / "site-art"
    artwork(folder)
    path = folder / "line.webp"
    path.unlink()
    if failure == "oversized":
        with path.open("wb") as stream:
            stream.truncate(web._MAX_ART_BYTES + 1)
        assert web._MAX_ART_BYTES == 4 * 1024 * 1024
    elif failure == "disguised":
        path.write_bytes(b"RIFF\x08\0\0\0WEBPfake")
    elif failure == "truncated":
        path.write_bytes(PIXELS[0][:-1])
    elif failure == "bad-frame":
        path.write_bytes(PIXELS[0][:20] + bytes(len(PIXELS[0]) - 20))
    elif failure == "symlink":
        path.symlink_to(folder / "smoke.webp")
    assets = web._assets(False, folder)
    assert all(not path.startswith("/art") for path in assets)
    assert all(b"scene" not in assets[path][0] and b"/art.css" not in assets[path][0] for path in PAGES)
    assert assets == web._assets(False)


def test_font_and_reading_styles():
    assets = web._assets(False)
    css = assets["/site.css"][0].decode()
    faces = re.findall(r"@font-face\s*{([^}]+)}", css)
    assert len(faces) == 2
    for face in faces:
        assert "font-family: Alegreya" in face and "font-weight: 400 900" in face
        if "latin-ext" in face:
            assert "unicode-range: U+0100" in face
    assert "18px/1.45 Alegreya" in css and "lining-nums tabular-nums" in css
    assert ":focus-visible" in css and "prefers-reduced-motion: no-preference" in css
    practice = assets["/practice.css"][0].decode()
    blocks = re.findall(r"#posting\s*{([^}]+)}", practice)
    sizes = [float(size) for block in blocks for size in re.findall(r"font-size: ([\d.]+)px", block)]
    assert min(sizes) >= 17
    assert float(re.search(r"line-height: ([\d.]+)", blocks[0])[1]) >= 1.45


def rgb(colors, name):
    value = colors[name]
    if value.startswith("#"):
        return tuple(bytes.fromhex(value[1:]))
    if ref := re.fullmatch(r"var\(--([\w-]+)\)", value):
        return rgb(colors, ref[1])
    mix = re.fullmatch(r"color-mix\(in srgb, var\(--([\w-]+)\) (\d+)%, var\(--([\w-]+)\)\)", value)
    assert mix, value
    weight = int(mix[2]) / 100
    return tuple(a * weight + b * (1 - weight) for a, b in zip(rgb(colors, mix[1]), rgb(colors, mix[3])))


def luminance(channels):
    def linear(value):
        v = value / 255
        return v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4

    return sum(weight * linear(c) for weight, c in zip((.2126, .7152, .0722), channels))


@pytest.mark.parametrize("choice", "123456", ids=NAMES)
def test_text_contrast_from_stylesheet(choice):
    css = web._assets(False)["/site.css"][0].decode()
    root = re.search(r":root\s*{([^}]+)}", css)[1]
    palette = re.search(rf'\[data-ch="{choice}"\]\s*{{([^}}]+)}}', css)[1]
    colors = dict(re.findall(r"--([\w-]+):\s*([^;]+);", root + palette))
    for background, foregrounds in {
        "bg": ("text", "muted", "accent", "due"),
        "panel": ("text", "muted", "accent", "due"),
        "soft": ("text", "soft-text"),
        "duebg": ("due",),
        "accent": ("on",),
    }.items():
        for foreground in foregrounds:
            low, high = sorted(luminance(rgb(colors, name)) for name in (background, foreground))
            ratio = (high + .05) / (low + .05)
            assert ratio >= 4.5, (choice, background, foreground, ratio)


def browser_check(check, *, saved=None):
    """Exercise the shipped scripts offline with small DOM and storage stand-ins."""
    if not shutil.which("node"):
        pytest.skip("Node is needed to exercise browser scripts")
    assets = web._assets(False)
    menu = assets["/"][0].decode().split('id="color-menu"', 1)[1]
    buttons = re.findall(r'value="(\d)">([^<]+)</button>', menu)
    setup = f'const buttons = {json.dumps(buttons)}, savedChoice = {json.dumps(saved)};\n' + r"""
    const assert = require("node:assert/strict");
    const storage = new Map([["site-theme", savedChoice]]);
    const localStorage = {getItem: k => storage.get(k), setItem: (k,v) => storage.set(k,v)};
    const location = {hash: "", pathname: "/"};
    let focus, copied;
    const navigator = {clipboard: {writeText: value => { copied = value; }}};
    const setTimeout = () => 0;
    function element(tag) {
      return {
        tag, hidden: true, dataset: {}, children: [], classList: new Set(),
        setAttribute(k,v) { this[k] = v; },
        addEventListener(k,v) { this[k] = v; },
        append(...items) { this.children.push(...items); },
        prepend(item) { this.children.unshift(item); },
        replaceChildren(...items) { this.children = items; },
        focus(opts) { assert.ok(opts.preventScroll); focus = this; },
        cloneNode() { return element(tag); }
      };
    }
    const nodes = {}, get = id => nodes[id] ??= element(id);
    const window = element("window"), root = element("html");
    const document = Object.assign(element("document"), {
      documentElement: root, getElementById: get, createElement: element,
      querySelectorAll: () => [], querySelector: () => element("svg")
    });
    const options = buttons.map(([value, textContent]) => Object.assign(element("button"), {value, textContent}));
    const trigger = get("theme"), menu = get("color-menu"), picker = get("colors");
    picker.contains = el => el === trigger || options.includes(el);
    menu.querySelectorAll = () => options;
    menu.querySelector = () => options.find(b => b["aria-pressed"] === "true");
    """
    scripts = "\n".join(assets[path][0].decode() for path in ("/site.js", "/today.js"))
    source = setup + scripts + "\n(async () => {\n" + check + "\n})().catch(e => { console.error(e); process.exitCode = 1; });"
    subprocess.run(["node"], input=source, text=True, check=True)


@pytest.mark.parametrize("saved", [None, "light", "dark", "unknown", "4"])
def test_saved_theme_migration_and_open_tabs(saved):
    browser_check("""
        assert.equal(site.unlocked, false);
        assert.equal(root.dataset.ch, savedChoice === "4" ? "4" : "1");
        if (savedChoice) assert.equal(storage.get("site-theme"), root.dataset.ch);
        assert.equal(get("color-name").textContent, menu.querySelector().textContent);
        for (const b of options) {
          assert.equal(b.children[0].dataset.ch, b.value);
          trigger.onclick();
          assert.equal(trigger["aria-expanded"], "true");
          assert.equal(focus, menu.querySelector());
          b.onclick();
          assert.equal(get("color-name").textContent, b.textContent);
          assert.equal(root.dataset.ch, b.value);
          assert.equal(storage.get("site-theme"), b.value);
          assert.equal(trigger["aria-expanded"], "false");
          assert.ok(menu.hidden && focus === trigger);
          assert.deepEqual(options.filter(o => o["aria-pressed"] === "true"), [b]);
        }
        window.storage({key: "site-theme", newValue: "2"});
        assert.equal(root.dataset.ch, "2");
        assert.equal(get("color-name").textContent, options[1].textContent);
        assert.equal(menu.querySelector(), options[1]);
        window.storage({key: null, newValue: null});
        assert.equal(root.dataset.ch, "1");
    """, saved=saved)


def test_escape_click_and_focus_out():
    browser_check("""
        trigger.onclick();
        let stopped = false;
        picker.keydown({key: "Escape", stopPropagation: () => {stopped = true;}});
        assert.ok(stopped && menu.hidden && focus === trigger);
        trigger.onclick();
        picker.focusout({relatedTarget: options[1]});
        assert.ok(!menu.hidden);
        picker.focusout({relatedTarget: null});
        assert.ok(menu.hidden);
        trigger.onclick();
        document.click({target: get("headline")});
        assert.ok(menu.hidden && trigger["aria-expanded"] === "false");
    """)


def test_address_wrap_and_clipboard():
    browser_check("""
        const address = "alexandra.long-address@example.org";
        const span = site.emailAddress(address);
        assert.equal(span.children[0], "alexandra.long-address");
        assert.equal(span.children[1].tag, "wbr");
        assert.equal(span.children[2], "@example.org");
        await copyAddress(address, span);
        assert.equal(copied, address);
    """)


def test_closed_picks_and_last_decision():
    browser_check("""
        const day = "2026-12-22", card = {age: "Posted today", day};
        const picks = [{...card, id: 1, closed: true}, {...card, id: 2}, {...card, id: 3}];
        const previous = {decision: "applied", title: "Analyst", company: "Example"};
        site.request = async () => ({day, picks, earlier: [], previous, empty: ""});
        const opened = [];
        openJob = async id => { opened.push(id); };
        await refresh();
        assert.equal(get("headline").textContent, "2 jobs to decide on");
        assert.equal(get("left").textContent, 2);
        assert.equal(get("previous").children[0].children[0], "Last decision: Applied, Analyst at Example");
        assert.deepEqual(opened, [2]);
        await get("picks").children[0].onclick();
        assert.deepEqual(opened, [2, 1]);
        picks[1].decision = "later";
        await refresh({decided: picks[1]});
        assert.equal(opened.at(-1), 3);
        assert.equal(get("headline").textContent, "1 job to decide on");
        picks[2].closed = true;
        await refresh();
        assert.equal(opened.at(-1), 2);
        assert.equal(get("headline").textContent, "New jobs arrive at 7:00 AM.");
        assert.equal(get("left").textContent, "");
        picks[1].closed = true;
        opened.length = 0;
        await refresh();
        assert.deepEqual(opened, []);
    """)
