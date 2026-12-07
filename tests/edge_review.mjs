// Drive the installed Edge through its loopback debugging endpoint (Node 22+).
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdir, mkdtemp, readFile, readdir, writeFile} from "node:fs/promises";
import path from "node:path";
import {setTimeout as delay} from "node:timers/promises";
import {pathToFileURL} from "node:url";

const root = path.resolve(process.argv[2]);
const attempt = await mkdtemp(path.join(root, "edge-run-"));
const profile = path.join(attempt, "profile");
const downloads = path.join(attempt, "downloads");
await mkdir(downloads, {recursive: true});
const edge = spawn(process.env.EDGE_PATH || "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", [
    "--headless=new", "--disable-background-networking", "--disable-sync", "--no-first-run",
    "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank",
], {windowsHide: true, stdio: "ignore"});

async function until(read) {
    for (let attempt = 0; attempt < 150; attempt++) {
        const value = await read();
        if (value) return value;
        await delay(100);
    }
    throw new Error("Timed out waiting for " + read.name);
}

let ws;
try {
    const portFile = path.join(profile, "DevToolsActivePort");
    const address = await until(async function debugAddress() {
        try { return await readFile(portFile, "utf8"); }
        catch (error) { if (error.code !== "ENOENT") throw error; }
    });
    const endpoint = "http://127.0.0.1:" + address.split("\n")[0].trim();
    const version = await (await fetch(endpoint + "/json/version")).json();
    assert.match(version.Browser, /Edg\//);
    const targets = await (await fetch(endpoint + "/json/list")).json();
    ws = new WebSocket(targets.find(t => t.type === "page").webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
    const errors = [], pending = new Map();
    let sequence = 0;
    ws.onmessage = event => {
        const msg = JSON.parse(event.data);
        if (msg.id) {
            pending.get(msg.id)(msg);
            pending.delete(msg.id);
        }
        if (msg.method === "Runtime.exceptionThrown" ||
            (msg.method === "Runtime.consoleAPICalled" && msg.params.type === "error")) {
            errors.push(msg.params);
        }
    };

    async function send(method, params = {}) {
        const id = ++sequence;
        const response = new Promise(resolve => pending.set(id, resolve));
        ws.send(JSON.stringify({id, method, params}));
        const message = await response;
        if (message.error) throw Error(JSON.stringify(message.error));
        return message.result;
    }
    async function evaluate(expression) {
        const response = await send("Runtime.evaluate", {expression, returnByValue: true});
        if (response.exceptionDetails) throw Error(response.exceptionDetails.text);
        return response.result.value;
    }
    async function click(selector) {
        const point = await evaluate(`(() => {
            const el = document.querySelector(${JSON.stringify(selector)});
            el.scrollIntoView({block: "center"});
            const r = el.getBoundingClientRect();
            return {x:r.x+r.width/2, y:r.y+r.height/2};
        })()`);
        for (const type of ["mousePressed", "mouseReleased"]) {
            await send("Input.dispatchMouseEvent", {...point, type, button:"left", clickCount:1});
        }
    }
    await send("Runtime.enable");
    await send("Page.enable");
    await send("Browser.setDownloadBehavior", {behavior:"allow", downloadPath:downloads});
    await send("Page.navigate", {url:pathToFileURL(path.join(root, "source/review.html")).href});
    await until(function pageReady() {
        return evaluate('document.readyState === "complete" && !!document.querySelector(".raw-record")');
    });
    const layout = [];
    async function checkLayout(state) {
        for (const width of [1440, 390]) {
            await send("Emulation.setDeviceMetricsOverride", {width, height:900, deviceScaleFactor:1, mobile:false});
            const size = await evaluate("({innerWidth, scrollWidth:document.documentElement.scrollWidth})");
            layout.push({state, ...size});
            assert.equal(size.innerWidth, width);
            assert.ok(size.scrollWidth <= width, state + ": " + size.scrollWidth + " > " + width);
        }
    }
    await checkLayout("collapsed");
    const count = await evaluate('document.querySelectorAll("details").length');
    assert.ok(count > 0);
    assert.equal(await evaluate('document.querySelectorAll("details[open]").length'), 0);
    for (let i = 0; i < count; i++) {
        await click("details:not([open]) > summary");
    }
    assert.equal(await evaluate('document.querySelectorAll("details[open]").length'), count);
    await checkLayout("expanded");
    const status = 'document.querySelector(".draft-status").textContent';
    await click(".reason-row button");
    assert.match(await evaluate(status), /选择/);
    await click('[name="verdict-0"][value="不通过"]');
    await click(".reason-row button");
    assert.match(await evaluate(status), /理由/);
    await click("#reason-0");
    await send("Input.insertText", {text:"目标 CR-1 在 B2A 被错误推翻"});
    await click(".reason-row button");
    const filename = await until(async function downloadedDraft() {
        return (await readdir(downloads)).find(name => name.endsWith(".json"));
    });
    assert.ok(await evaluate('document.querySelector(".draft-preview").getBoundingClientRect().height > 0'));
    assert.equal(await evaluate('document.querySelectorAll("details[open]").length'), count);
    await checkLayout("expanded-with-preview");
    assert.deepEqual(errors, []);
    const observation = {browser:version.Browser, download:path.join(downloads, filename),
        widths:[1440,390], layout, expandedDetails:count, panelsExpanded:["assistant-details","raw-record"], errors};
    await writeFile(path.join(root,"edge-observation.json"), JSON.stringify(observation,null,2));
    await send("Browser.close");
} finally {
    ws?.close();
    edge.kill();
}
