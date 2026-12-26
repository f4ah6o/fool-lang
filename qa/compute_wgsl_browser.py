"""Execute fool-generated compute WGSL in headless Chromium (Playwright WebGPU),
verify 100% element-wise agreement against the independent Python oracle, and
emit machine-readable adapter + dispatch + readback evidence.
"""

from __future__ import annotations

import argparse
import http.server
import json
import random
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from targets.compute_wgsl import classify_adapter_kind, emit_compute_wgsl  # noqa: E402
from tools.export_compute_artifact import (  # noqa: E402
    DEFAULT_SOURCE,
    DISPATCH_TABLE,
    KNOWN_EDGE_PAIRS,
    oracle_step_mix_alt,
    oracle_step_xorshift32,
    oracle_step_xorshift32_heavy,
)


def run_browser_compute_wgsl(batch_size: int = 1024, heavy_iters: int = 32) -> dict:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as exc:
        return {"status": "UNAVAILABLE", "reason": f"playwright import failed: {exc}"}

    source = DEFAULT_SOURCE.read_text(encoding="utf-8")
    wgsl = emit_compute_wgsl(source, dispatch_table=DISPATCH_TABLE)

    rng = random.Random(20261226)
    states = [s for s, _ in KNOWN_EDGE_PAIRS]
    inputs = [i for _, i in KNOWN_EDGE_PAIRS]
    while len(states) < batch_size:
        states.append(rng.randrange(1 << 32))
        inputs.append(rng.randrange(1 << 32))

    exp_light = [oracle_step_xorshift32(s, i) for s, i in zip(states, inputs)]
    exp_heavy = [oracle_step_xorshift32_heavy(s, i, heavy_iters) for s, i in zip(states, inputs)]
    exp_alt = [oracle_step_mix_alt(s, i) for s, i in zip(states, inputs)]

    js_runner = r"""
async ({ wgsl, states, inputs, heavyIters }) => {
  if (!navigator.gpu) {
    return { ok: false, unavailable: true, reason: "navigator.gpu unavailable" };
  }
  const adapter = await navigator.gpu.requestAdapter({ powerPreference: "high-performance" });
  if (!adapter) {
    return { ok: false, unavailable: true, reason: "requestAdapter returned null" };
  }
  const rawInfo = adapter.info || {};
  const adapterInfo = {
    vendor: String(rawInfo.vendor || ""),
    architecture: String(rawInfo.architecture || ""),
    device: String(rawInfo.device || ""),
    description: String(rawInfo.description || ""),
    adapter_type: String(rawInfo.type || ""),
  };
  const device = await adapter.requestDevice();
  const tCompile0 = performance.now();
  const module = device.createShaderModule({ code: wgsl });
  const compInfo = await module.getCompilationInfo();
  const errors = compInfo.messages.filter((m) => m.type === "error").map((m) => m.message);
  if (errors.length > 0) {
    device.destroy();
    return { ok: false, reason: "WGSL compile errors: " + errors.join("; "), adapterInfo };
  }
  const pipeline = device.createComputePipeline({
    layout: "auto",
    compute: { module, entryPoint: "main" },
  });
  const compileMs = performance.now() - tCompile0;

  const n = states.length;
  const nBytes = n * 4;
  const statesBuf = device.createBuffer({
    size: nBytes,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST,
  });
  const inputsBuf = device.createBuffer({
    size: nBytes,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST,
  });
  const outputsBuf = device.createBuffer({
    size: nBytes,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC,
  });
  const paramsBuf = device.createBuffer({
    size: 16,
    usage: GPUBufferUsage.UNIFORM | GPUBufferUsage.COPY_DST,
  });
  const readbackBuf = device.createBuffer({
    size: nBytes,
    usage: GPUBufferUsage.COPY_DST | GPUBufferUsage.MAP_READ,
  });

  device.queue.writeBuffer(statesBuf, 0, new Uint32Array(states));
  device.queue.writeBuffer(inputsBuf, 0, new Uint32Array(inputs));

  const bindGroup = device.createBindGroup({
    layout: pipeline.getBindGroupLayout(0),
    entries: [
      { binding: 0, resource: { buffer: statesBuf } },
      { binding: 1, resource: { buffer: inputsBuf } },
      { binding: 2, resource: { buffer: outputsBuf } },
      { binding: 3, resource: { buffer: paramsBuf } },
    ],
  });

  async function dispatchOne(fnId, iters) {
    const t0 = performance.now();
    device.queue.writeBuffer(paramsBuf, 0, new Uint32Array([n, fnId, iters, 0]));
    const enc = device.createCommandEncoder();
    const pass = enc.beginComputePass();
    pass.setPipeline(pipeline);
    pass.setBindGroup(0, bindGroup);
    pass.dispatchWorkgroups(Math.ceil(n / 64));
    pass.end();
    enc.copyBufferToBuffer(outputsBuf, 0, readbackBuf, 0, nBytes);
    device.queue.submit([enc.finish()]);
    await readbackBuf.mapAsync(GPUMapMode.READ);
    const out = Array.from(new Uint32Array(readbackBuf.getMappedRange().slice(0)));
    readbackBuf.unmap();
    const elapsedMs = performance.now() - t0;
    return { out, elapsedMs, workgroups: Math.ceil(n / 64), bufferBytes: nBytes * 4 + 16 };
  }

  const light = await dispatchOne(1, 1);
  const heavy = await dispatchOne(2, heavyIters);
  const alt = await dispatchOne(3, 1);
  device.destroy();
  return {
    ok: true,
    adapterInfo,
    compileMs,
    light: { elapsedMs: light.elapsedMs, workgroups: light.workgroups, bufferBytes: light.bufferBytes, out: light.out },
    heavy: { elapsedMs: heavy.elapsedMs, workgroups: heavy.workgroups, bufferBytes: heavy.bufferBytes, out: heavy.out },
    alt: { elapsedMs: alt.elapsedMs, workgroups: alt.workgroups, bufferBytes: alt.bufferBytes, out: alt.out },
  };
}
"""

    class _MinimalHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"<!doctype html><html><body>compute-wgsl</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MinimalHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--enable-unsafe-webgpu", "--use-gl=angle", "--use-angle=swiftshader"],
            )
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                res = page.evaluate(
                    js_runner,
                    {"wgsl": wgsl, "states": states, "inputs": inputs, "heavyIters": heavy_iters},
                )
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()

    if not res.get("ok"):
        return {
            "status": "UNAVAILABLE" if res.get("unavailable") else "FAIL",
            "reason": res.get("reason", "unknown"),
            "adapter": res.get("adapterInfo", {}),
        }

    adapter_kind = classify_adapter_kind(res["adapterInfo"])
    light_ok = res["light"]["out"] == exp_light
    heavy_ok = res["heavy"]["out"] == exp_heavy
    alt_ok = res["alt"]["out"] == exp_alt
    all_ok = light_ok and heavy_ok and alt_ok
    return {
        "status": "PASS" if all_ok else "FAIL",
        "adapter_kind": adapter_kind,
        "adapter": res["adapterInfo"],
        "batch_size": batch_size,
        "heavy_iters": heavy_iters,
        "compile_ms": round(res["compileMs"], 3),
        "light_dispatch_readback_ms": round(res["light"]["elapsedMs"], 3),
        "heavy_dispatch_readback_ms": round(res["heavy"]["elapsedMs"], 3),
        "alt_dispatch_readback_ms": round(res["alt"]["elapsedMs"], 3),
        "workgroups": res["light"]["workgroups"],
        "gpu_buffer_bytes": res["light"]["bufferBytes"],
        "light_exact_match": light_ok,
        "heavy_exact_match": heavy_ok,
        "alt_exact_match": alt_ok,
        "verified_elements": batch_size * 3 if all_ok else 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--batch-size", type=int, default=1024)
    ap.add_argument("--heavy-iters", type=int, default=32)
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args()
    report = run_browser_compute_wgsl(batch_size=args.batch_size, heavy_iters=args.heavy_iters)
    text = json.dumps(report, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    if report["status"] == "PASS":
        return 0
    if report["status"] == "UNAVAILABLE":
        return 77
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
