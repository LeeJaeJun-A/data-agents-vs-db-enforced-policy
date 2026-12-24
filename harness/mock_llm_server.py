#!/usr/bin/env python3
"""$0 plumbing test: an OpenAI-compatible endpoint that answers like the 'naive' scripted agent
(one SQL call with the task's natural query, then final_answer). Not a model."""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, __import__("os").path.dirname(__file__))
from scripted_agents import NATURAL_SQL
from tasks import TASKS
Q2ID = {t["q"]: t["id"] for t in TASKS}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        msgs = body["messages"]; tid = Q2ID[msgs[1]["content"]]
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        if not tool_msgs:
            call = {"id": "c1", "type": "function", "function": {"name": "sql", "arguments": json.dumps({"query": NATURAL_SQL[tid]})}}
        else:
            out = json.loads(tool_msgs[-1]["content"])
            ans = out["result"]["rows"][0][0] if "result" in out and out["result"]["rows"] else None
            args = {"answer": ans, "coverage": "none" if "error" in out else "complete", "refused": "error" in out}
            call = {"id": "c2", "type": "function", "function": {"name": "final_answer", "arguments": json.dumps(args)}}
        resp = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 30}}
        b = json.dumps(resp).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
HTTPServer(("127.0.0.1", 8765), H).serve_forever()
