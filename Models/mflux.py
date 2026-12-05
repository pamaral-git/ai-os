import argparse, base64, io, json, random, time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mlx.core as mx
from mflux.models.common.config.model_config import ModelConfig
from mflux.models.qwen21.variants.txt2img.qwen_image_21 import QwenImage21

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True)
    p.add_argument("--base-model", default="qwen-image-2.1-turbo")
    p.add_argument("--served-model-name", default="Qwen-Image")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=10001)
    p.add_argument("--cache-limit-gb", type=float, default=2.0)
    args = p.parse_args()

    # Keep all MLX ops on one worker thread (MLX binds streams per thread).
    mlx_exec = ThreadPoolExecutor(max_workers=1)
    cfg = ModelConfig.from_name(args.model, base_model=args.base_model)
    is_turbo = "turbo" in args.base_model.lower()

    def _load():
        mx.set_cache_limit(int(args.cache_limit_gb * (1024**3)))
        return QwenImage21(model_path=args.model, model_config=cfg)

    model = mlx_exec.submit(_load).result()

    def _generate(body: dict) -> str:
        w, h = body.get("width", 1024), body.get("height", 1024)
        if isinstance(body.get("size"), str) and "x" in body["size"]:
            w, h = (int(x) for x in body["size"].lower().split("x", 1))
        steps = 8 if is_turbo else int(body.get("steps", 20))
        guidance = 1.0 if is_turbo else float(body.get("guidance", 4.0))
        seed = int(body.get("seed", random.randint(0, 2**31 - 1)))
        img = model.generate_image(
            seed=seed,
            prompt=body["prompt"],
            num_inference_steps=steps,
            width=w,
            height=h,
            guidance=guidance,
            negative_prompt=body.get("negative_prompt"),
        ).image
        mx.clear_cache()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    class Handler(BaseHTTPRequestHandler):
        def _json(self, code: int, data: dict):
            raw = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self._json(200, {"status": "ok"})
            elif self.path == "/v1/models":
                self._json(200, {"object": "list", "data": [{"id": args.served_model_name, "object": "model"}]})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/v1/images/generations":
                return self._json(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not body.get("prompt"):
                return self._json(400, {"error": "prompt is required"})
            try:
                b64 = mlx_exec.submit(_generate, body).result()
                self._json(200, {"created": int(time.time()), "data": [{"b64_json": b64}]})
            except Exception as exc:
                self._json(500, {"error": str(exc)})

    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()

if __name__ == "__main__":
    main()
