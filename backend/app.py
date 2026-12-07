from fastapi import FastAPI, Request, Header, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv
import os
import sys
import anthropic
import json
import asyncio
import subprocess
import re
import time
import uuid
import codecs
import hashlib
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
from collections import defaultdict

load_dotenv()

# ── Logging ────────────────────────────────────────────────────────────────────
logger = logging.getLogger("codeincant")
logger.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
_ch  = logging.StreamHandler(sys.stdout)
_ch.setFormatter(_fmt)
logger.addHandler(_ch)
try:
    _fh = RotatingFileHandler("codeincant.log", maxBytes=10 * 1024 * 1024, backupCount=5)
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)
except OSError:
    pass  # read-only FS — stdout only

_DEV_ORIGINS = [
    "http://localhost:5174", "http://localhost:5173",
    "http://127.0.0.1:5173", "http://127.0.0.1:5174",
    "capacitor://localhost", "https://localhost",
]
_extra = os.getenv("CORS_ORIGINS", "")
_ALLOWED_ORIGINS = _DEV_ORIGINS + [o.strip() for o in _extra.split(",") if o.strip()]

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
MODEL = "claude-sonnet-4-6"

# ── Rate limiting (in-memory, per IP) ─────────────────────────────────────────
class _RateLimiter:
    def __init__(self, calls: int, period: int):
        self.calls  = calls
        self.period = period
        self._store: dict[str, list[float]] = defaultdict(list)
        self._lock  = asyncio.Lock()

    async def is_allowed(self, key: str) -> bool:
        async with self._lock:
            now = time.time()
            # Evict stale keys so a flood of distinct IPs can't grow memory forever.
            if len(self._store) > 10_000:
                stale = [k for k, ts in self._store.items() if not ts or now - ts[-1] >= self.period]
                for k in stale:
                    del self._store[k]
            filtered = [t for t in self._store.get(key, []) if now - t < self.period]
            if len(filtered) >= self.calls:
                self._store[key] = filtered
                return False
            filtered.append(now)
            self._store[key] = filtered
            return True

_ai_limiter      = _RateLimiter(calls=60, period=3600)   # 60 AI requests/hour per IP
_sandbox_limiter = _RateLimiter(calls=20, period=3600)   # 20 sandbox runs/hour per IP

# ── Auth — BYOK (user provides their own Anthropic key) ───────────────────────
async def _require_key(x_api_key: str = Header(default=None)) -> str:
    if not x_api_key or not x_api_key.strip().startswith("sk-ant-"):
        raise HTTPException(
            status_code=401,
            detail="Anthropic API key required. Add it in CodeIncant ⚙ Settings.",
        )
    return x_api_key.strip()

def _client(api_key: str) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(api_key=api_key)

# The sandbox never calls Anthropic, so a key that merely starts with "sk-ant-"
# would let anyone run code. Verify the key once with a free models.list call and
# cache the result (by hash, never the raw key) for 10 minutes.
_KEY_TTL = 600
_valid_keys: dict[str, float] = {}

async def _require_valid_key(api_key: str = Depends(_require_key)) -> str:
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    now = time.time()
    if _valid_keys.get(digest, 0) > now:
        return api_key
    try:
        await _client(api_key).models.list(limit=1)
    except anthropic.AuthenticationError:
        raise HTTPException(status_code=401, detail="Invalid API key. Check your key in ⚙ Settings.")
    except anthropic.PermissionDeniedError:
        raise HTTPException(status_code=401, detail="This API key is not permitted. Check your key in ⚙ Settings.")
    except Exception:
        raise HTTPException(status_code=503, detail="Could not verify API key right now. Try again shortly.")
    if len(_valid_keys) > 10_000:
        for k in [k for k, exp in _valid_keys.items() if exp <= now]:
            del _valid_keys[k]
    _valid_keys[digest] = now + _KEY_TTL
    return api_key

# ── Client IP ──────────────────────────────────────────────────────────────────
# Only trust the proxy's X-Real-IP header when the connection comes from the
# local nginx. A client-supplied X-Forwarded-For is never trusted, otherwise
# anyone can rotate fake IPs and bypass every rate limit.
def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    try:
        from_proxy = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        from_proxy = False
    if from_proxy:
        real = request.headers.get("X-Real-IP", "").strip()
        if real:
            return real
    return peer or "?"

# ── Request logging middleware ─────────────────────────────────────────────────
@app.middleware("http")
async def _log_requests(request: Request, call_next):
    start    = time.perf_counter()
    response = await call_next(request)
    ms = int((time.perf_counter() - start) * 1000)
    logger.info("%s %s %s %d %dms", _client_ip(request), request.method, request.url.path, response.status_code, ms)
    return response

async def _check_ai_rate(request: Request):
    if not await _ai_limiter.is_allowed(_client_ip(request)):
        raise HTTPException(status_code=429, detail="Rate limit exceeded (60 AI requests/hour). Try again later.")

# ── OS context ─────────────────────────────────────────────────────────────────
OS_CONTEXT = {
    "linux":   "Target OS: Linux (Ubuntu/Debian). Use bash, apt, systemctl.",
    "macos":   "Target OS: macOS. Use zsh/bash, brew, launchctl.",
    "windows": "Target OS: Windows. Use PowerShell 7+, winget, sc.exe.",
    "kali":    "Target OS: Kali Linux. Use bash. Prefer tools available in Kali (nmap, netcat, metasploit, etc.).",
    "docker":  "Target environment: Docker container. Use bash, Alpine/Debian base.",
    "chromebook": "Target OS: ChromeOS (Chromebook). Use bash within the Linux (Crostini) container — Debian-based, apt for packages. For ChromeOS-only tasks (no Linux container) use crosh commands instead, noting crosh is a limited diagnostic shell, not a full POSIX shell.",
}

def os_ctx(profile: str) -> str:
    return OS_CONTEXT.get(profile, OS_CONTEXT["linux"])

def parse_json(raw: str, fallback: dict) -> dict:
    from json_repair import repair_json
    try:
        text = raw.strip()
        if text.startswith("```"):
            text = "\n".join(text.split("\n")[1:])
        if text.endswith("```"):
            text = "\n".join(text.split("\n")[:-1])
        text  = text.strip()
        start = text.find("{")
        end   = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start:end + 1]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return json.loads(repair_json(text))
    except Exception:
        return fallback

def _clean_raw_code(raw: str) -> str:
    """Best-effort code recovery when the model's JSON response couldn't be parsed at all.
    Strips markdown fences, salvages a code field from truncated/malformed JSON, and
    un-escapes leftover \\n/\\t/\\"/\\\\ so literal escape sequences never reach the client."""
    text = raw.strip()
    if text.startswith("```"):
        text = "\n".join(text.split("\n")[1:])
    if text.endswith("```"):
        text = "\n".join(text.split("\n")[:-1])
    text = text.strip()

    m = re.search(r'"(?:improved_code|fixed_code|script|converted_code)"\s*:\s*"(.*)', text, re.DOTALL)
    if m:
        text = re.split(r'(?<!\\)"\s*,\s*"\w+"\s*:', m.group(1))[0]
        text = re.sub(r'(?<!\\)"\s*\}\s*$', "", text)

    if "\\n" in text and "\n" not in text:
        text = (text.replace("\\r\\n", "\n")
                     .replace("\\n", "\n")
                     .replace("\\t", "\t")
                     .replace('\\"', '"')
                     .replace("\\\\", "\\"))
    return text.strip()

# ── Request models ─────────────────────────────────────────────────────────────
class GenerateReq(BaseModel):
    prompt: str
    os_profile: str = "linux"
    language: str = "bash"

class SimulateReq(BaseModel):
    prompt: str = ""
    code: str = ""
    language: str = "bash"
    os_profile: str = "linux"

class DebugReq(BaseModel):
    code: str
    error: str = ""
    language: str = "bash"
    os_profile: str = "linux"
    screenshot_b64: str = ""
    image_type: str = "image/png"

class AnalyzeReq(BaseModel):
    code: str
    os_profile: str = "linux"
    language: str = "shell"

class ConvertReq(BaseModel):
    code: str
    from_lang: str
    to_lang: str

class ImproveReq(BaseModel):
    code: str
    mode: str
    language: str = "bash"
    os_profile: str = "linux"

class CheatReq(BaseModel):
    category: str
    command: str
    params: dict = {}
    os_profile: str = "linux"

class TutorReq(BaseModel):
    code: str
    language: str = "bash"
    level: str = "beginner"

class SandboxReq(BaseModel):
    code: str
    language: str = "bash"
    timeout: int = 15
    stdin: str = ""

class SecurityReq(BaseModel):
    code: str
    language: str = "bash"
    os_profile: str = "linux"

class WorkflowReq(BaseModel):
    description: str
    os_profile: str = "linux"
    step_count: int = 0

# ── Sandbox config ─────────────────────────────────────────────────────────────
SANDBOX_IMAGES = {
    "bash":       "bash:5",
    "zsh":        "codeincant-zsh:latest",   # built from deploy/sandbox/zsh.Dockerfile
    "shell":      "alpine:latest",
    "python":     "python:3.12-alpine",
    "javascript": "node:20-alpine",
    "ruby":       "ruby:3-alpine",
}

SANDBOX_ENTRYPOINTS = {
    "bash":       ["bash", "-c"],
    "zsh":        ["zsh", "-c"],
    "shell":      ["sh", "-c"],
    "python":     ["python3", "-c"],
    "javascript": ["node", "-e"],
    "ruby":       ["ruby", "-e"],
}

SANDBOX_MAX_OUTPUT = 256 * 1024          # bytes of stdout+stderr before the run is killed
SANDBOX_MAX_CODE   = 64 * 1024           # bytes of submitted code
SANDBOX_MAX_STDIN  = 64 * 1024
_sandbox_slots     = asyncio.Semaphore(4)  # concurrent runs across all users
_bg_tasks: set     = set()

def _sandbox_cmd(lang: str, name: str, code: str) -> list[str]:
    """One throwaway container per run: nothing is shared between users and
    nothing survives the run. Unprivileged user, read-only root, no network,
    no capabilities, hard CPU / memory / process caps."""
    entry, *args = SANDBOX_ENTRYPOINTS[lang]
    return [
        "docker", "run", "--rm", "-i",
        "--name", name,
        "--network", "none",
        "--memory", "128m", "--memory-swap", "128m",
        "--cpus", "0.5",
        "--pids-limit", "64",
        "--read-only",
        "--tmpfs", "/tmp:size=16m,mode=1777",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--env", "HOME=/tmp",
        "--workdir", "/tmp",
        "--entrypoint", entry,
        SANDBOX_IMAGES[lang],
        *args, code,
    ]

async def _docker_kill(name: str):
    proc = await asyncio.create_subprocess_exec(
        "docker", "rm", "-f", name,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()

def _remove_legacy_containers():
    # Older versions kept one long-lived, shared container per language.
    # Remove them on startup so anything planted in them dies with them.
    for lang in SANDBOX_IMAGES:
        subprocess.run(["docker", "rm", "-f", f"sfai-sandbox-{lang}"], capture_output=True)

try:
    _remove_legacy_containers()
except Exception as e:
    logger.warning("could not clean up legacy sandbox containers: %s", e)

BLOCK_PATTERNS = [
    (r":\(\)\s*\{.*:\s*\|.*:.*&",          "Fork bomb detected"),
    (r":\(\)\s*\{.*\}",                    "Fork bomb pattern detected"),
    (r"dd\s+if=/dev/(zero|urandom).*of=/dev", "Disk destruction command blocked"),
    (r"mkfs\b",                             "Filesystem formatter blocked"),
    (r">\s*/dev/sd[a-z]",                   "Direct device write blocked"),
    (r"\bnsenter\b",                        "Namespace escape attempt blocked"),
    (r"\bunshare\b.*--(?:mount|pid|net)",   "Namespace escape blocked"),
    (r"docker\s+(run|exec|pull|build)\b",   "Docker CLI inside sandbox blocked"),
    (r"/proc/self/exe",                     "Process self-reference blocked"),
    (r"chmod\s+[0-9]*[67][0-9]{2}\s+/",    "Dangerous permission change on root path blocked"),
]

WARN_PATTERNS = [
    (r"\brm\s+-[^\s]*r",                                    "Recursive delete — affects only container"),
    (r"\bchmod\b",                                          "Permission change — contained to sandbox"),
    (r"\bcurl\b|\bwget\b|\bfetch\b",                        "Network access is disabled in sandbox"),
    (r"\bsudo\b|\bsu\b",                                    "Privilege escalation has no effect — already root inside container"),
    (r"os\.system|subprocess\.(?:run|call|check_output|Popen)", "Shell execution detected"),
    (r"\beval\s*\(|\bexec\s*\(",                            "Dynamic code execution detected"),
    (r"base64\s+-d\s*\|.*(?:bash|sh)\b",                    "Encoded command execution pattern"),
    (r"__import__\s*\(\s*['\"]os['\"]",                     "Dynamic OS module import detected"),
]

def scan_code(code: str):
    for pattern, reason in BLOCK_PATTERNS:
        if re.search(pattern, code, re.IGNORECASE | re.DOTALL):
            return "blocked", reason
    warnings = []
    for pattern, reason in WARN_PATTERNS:
        if re.search(pattern, code, re.IGNORECASE):
            warnings.append(reason)
    return "ok", warnings

# ── Streaming helpers ──────────────────────────────────────────────────────────
async def _sse_stream(
    ac: anthropic.AsyncAnthropic,
    system_prompt: str,
    user_content,
    fallback: dict,
    max_tokens: int = 4096,
):
    try:
        accumulated = ""
        async with ac.messages.stream(
            model=MODEL,
            max_tokens=max_tokens,
            system=system_prompt,
            messages=[{"role": "user", "content": user_content}],
        ) as stream:
            async for text in stream.text_stream:
                accumulated += text
                yield f"data: {json.dumps({'text': text})}\n\n"
        result = parse_json(accumulated, fallback)
        yield f"data: {json.dumps({'done': True, 'result': result})}\n\n"
    except anthropic.AuthenticationError:
        yield f"data: {json.dumps({'error': 'Invalid API key. Check your key in ⚙ Settings.'})}\n\n"
    except anthropic.RateLimitError:
        yield f"data: {json.dumps({'error': 'Anthropic rate limit reached on your key. Wait a moment and retry.'})}\n\n"
    except Exception as e:
        yield f"data: {json.dumps({'error': str(e)})}\n\n"

def sse_response(gen):
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

# ── Health check ───────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL}

# ── Endpoints ──────────────────────────────────────────────────────────────────
@app.post("/generate/stream")
async def generate_stream(request: Request, req: GenerateReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant. Generate a complete, working script based on the user's description.
Keep the script focused and production-quality. Avoid unnecessary verbosity in comments.

Return ONLY valid JSON with no markdown or backticks:
{{
  "script": "the complete script",
  "explanation": "clear explanation of what it does",
  "plan": ["step 1", "step 2"],
  "dependencies": ["dep1"],
  "security_flags": ["warning if dangerous command detected"],
  "optimization_tips": ["tip1"]
}}"""
    fallback = {
        "script": "", "explanation": "", "plan": [],
        "dependencies": [], "security_flags": [], "optimization_tips": []
    }
    return sse_response(_sse_stream(_client(api_key), system, req.prompt, fallback))


@app.post("/debug/stream")
async def debug_stream(request: Request, req: DebugReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant debugger. Analyze the code and error, then return ONLY valid JSON with no markdown or backticks:
{{
  "explanation": "what caused the error",
  "fixed_code": "the corrected, complete code",
  "problematic_lines": ["description of each problematic section"],
  "why_it_occurred": "root cause explanation",
  "prevention_tips": ["tip1"],
  "security_flags": ["any security issues found"]
}}"""
    content = []
    if req.screenshot_b64:
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": req.image_type, "data": req.screenshot_b64}
        })
        content.append({"type": "text", "text": "Above is a screenshot of the error. Analyze it and the code below."})
    user_text = f"Code:\n{req.code}"
    if req.error:
        user_text += f"\n\nError output:\n{req.error}"
    content.append({"type": "text", "text": user_text})
    fallback = {
        "explanation": "", "fixed_code": req.code,
        "problematic_lines": [], "why_it_occurred": "",
        "prevention_tips": [], "security_flags": []
    }
    return sse_response(_sse_stream(_client(api_key), system, content, fallback))


@app.post("/analyze/stream")
async def analyze_stream(request: Request, req: AnalyzeReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant reverse analyzer. Thoroughly analyze the provided code.

Return ONLY valid JSON with no markdown or backticks:
{{
  "summary": "overall explanation of what the script does",
  "line_by_line": ["Line 1: explanation", "Line 2: explanation"],
  "dependencies": ["dep1"],
  "security_risks": ["risk1"],
  "suspicious_behavior": ["behavior1"],
  "optimization_suggestions": ["suggestion1"],
  "security_flags": ["critical security issue if any"]
}}"""
    fallback = {
        "summary": "", "line_by_line": [], "dependencies": [],
        "security_risks": [], "suspicious_behavior": [],
        "optimization_suggestions": [], "security_flags": []
    }
    return sse_response(_sse_stream(_client(api_key), system, req.code, fallback))


@app.post("/convert/stream")
async def convert_stream(request: Request, req: ConvertReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""You are CodeIncant script converter.
Convert the code from {req.from_lang} to {req.to_lang}, preserving all functionality.

Return ONLY valid JSON with no markdown or backticks:
{{
  "converted_code": "the complete converted code",
  "notes": ["important behavioral difference or note"],
  "dependencies": ["required package or tool"]
}}"""
    fallback = {"converted_code": "", "notes": [], "dependencies": []}
    return sse_response(_sse_stream(_client(api_key), system, req.code, fallback))


@app.post("/improve/stream")
async def improve_stream(request: Request, req: ImproveReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    ac = _client(api_key)
    instructions = {
        "simplify":   "Simplify and streamline the code. Make it shorter, cleaner, and remove redundancy.",
        "comments":   "Add thorough, helpful comments explaining every section and non-obvious line.",
        "production": "Make it production-ready: add error handling, input validation, logging, and follow best practices.",
        "beginner":   "Rewrite for beginners: simple logic, verbose variable names, explain everything in comments.",
    }
    instruction = instructions.get(req.mode, "Improve the code.")
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant code improver. {instruction}

CRITICAL: Return ONLY a single raw JSON object. No markdown, no backticks, no code fences anywhere.
The improved_code field must contain the raw script text (use \\n for newlines inside the JSON string).
{{
  "improved_code": "raw script text here with \\n for newlines",
  "changes_made": ["change 1", "change 2"]
}}"""

    async def _gen():
        accumulated = ""
        try:
            async with ac.messages.stream(
                model=MODEL, max_tokens=4096, system=system,
                messages=[{"role": "user", "content": req.code}],
            ) as stream:
                async for text in stream.text_stream:
                    accumulated += text
                    yield f"data: {json.dumps({'text': text})}\n\n"
            result = parse_json(accumulated, {"improved_code": _clean_raw_code(accumulated), "changes_made": []})
            ic = result.get("improved_code", "")
            if isinstance(ic, str) and ic.strip().startswith("```"):
                inner = parse_json(ic, {})
                if inner.get("improved_code"):
                    result["improved_code"] = inner["improved_code"]
                    if not result.get("changes_made") and inner.get("changes_made"):
                        result["changes_made"] = inner["changes_made"]
                else:
                    result["improved_code"] = _clean_raw_code(ic)
            yield f"data: {json.dumps({'done': True, 'result': result})}\n\n"
        except anthropic.AuthenticationError:
            yield f"data: {json.dumps({'error': 'Invalid API key. Check your key in ⚙ Settings.'})}\n\n"
        except anthropic.RateLimitError:
            yield f"data: {json.dumps({'error': 'Anthropic rate limit reached on your key. Wait a moment and retry.'})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return sse_response(_gen())


@app.post("/simulate/stream")
async def simulate_stream(request: Request, req: SimulateReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant in dry-run simulation mode. Walk through what this script does step by step WITHOUT executing it.

Return ONLY valid JSON with no markdown or backticks:
{{
  "summary": "one-sentence summary of what this script does",
  "steps": [
    {{"action": "short action label", "detail": "what exactly happens here"}}
  ],
  "risk_level": "low",
  "side_effects": ["creates file X", "modifies registry key Y"],
  "warnings": ["dangerous pattern: rm -rf without guard"]
}}
risk_level must be exactly: low, medium, or high.
Be thorough — cover every meaningful operation."""
    user_content = f"Code:\n```{req.language}\n{req.code or req.prompt}\n```"
    fallback = {"summary": "", "steps": [], "risk_level": "low", "side_effects": [], "warnings": []}
    return sse_response(_sse_stream(_client(api_key), system, user_content, fallback, max_tokens=2048))


@app.post("/cheatsheet/stream")
async def cheatsheet_stream(request: Request, req: CheatReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}

You are CodeIncant command builder. Build a complete command for the given tool and parameters.

Return ONLY valid JSON with no markdown or backticks:
{{
  "command_string": "the complete ready-to-run command",
  "explanation": "what each part of the command does",
  "examples": ["example 1", "example 2"],
  "warnings": ["warning if dangerous"]
}}"""
    params_str = json.dumps(req.params) if req.params else "default usage"
    user_text = f"Category: {req.category}\nCommand/Tool: {req.command}\nParameters: {params_str}"
    fallback = {"command_string": "", "explanation": "", "examples": [], "warnings": []}
    return sse_response(_sse_stream(_client(api_key), system, user_text, fallback, max_tokens=2048))


@app.post("/tutor/stream")
async def tutor_stream(request: Request, req: TutorReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    level_ctx = (
        "Explain as if talking to a complete beginner. Use simple analogies, avoid jargon, define every term."
        if req.level == "beginner"
        else "Assume expert-level knowledge. Discuss performance implications, edge cases, idiomatic patterns, and non-obvious behaviour. Skip basics entirely."
        if req.level == "expert"
        else "Explain for an intermediate programmer who knows basics but wants deeper understanding."
    )
    system = f"""You are CodeIncant Tutor. {level_ctx}
Language: {req.language}

Analyze the code and return ONLY valid JSON with no markdown or backticks:
{{
  "title": "short descriptive title for what this script does",
  "overview": "1-2 sentence plain-English summary of what the whole script accomplishes",
  "annotated_lines": [
    {{
      "line_range": "1",
      "code": "the exact line(s) of code",
      "explanation": "plain English explanation of what this line does",
      "concept": "the programming concept demonstrated (e.g. variable, loop, function call)"
    }}
  ],
  "key_concepts": ["concept 1 taught by this script", "concept 2"],
  "common_mistakes": ["mistake beginners make with this pattern"],
  "exercises": ["exercise 1 to reinforce understanding", "exercise 2"],
  "next_steps": ["what to learn next"]
}}
Group consecutive lines that work together into a single annotated_lines entry. Aim for 5-15 entries."""
    fallback = {
        "title": "Script Analysis", "overview": "", "annotated_lines": [],
        "key_concepts": [], "common_mistakes": [], "exercises": [], "next_steps": [],
    }
    return sse_response(_sse_stream(_client(api_key), system, req.code, fallback))


@app.post("/sandbox/stream")
async def sandbox_stream(request: Request, req: SandboxReq, api_key: str = Depends(_require_valid_key)):
    ip = _client_ip(request)
    if not await _sandbox_limiter.is_allowed(ip):
        async def _limited():
            yield f"data: {json.dumps({'error': 'Sandbox rate limit exceeded (20 runs/hour). Try again later.'})}\n\n"
        return sse_response(_limited())

    async def _gen():
        lang = req.language.lower()
        if lang not in SANDBOX_IMAGES:
            yield f"data: {json.dumps({'error': f'Language {lang!r} not supported'})}\n\n"
            return
        if len(req.code.encode()) > SANDBOX_MAX_CODE or len(req.stdin.encode()) > SANDBOX_MAX_STDIN:
            yield f"data: {json.dumps({'error': 'Code or stdin too large for the sandbox (64 KB max each).'})}\n\n"
            return

        status, detail = scan_code(req.code)
        if status == "blocked":
            yield f"data: {json.dumps({'blocked': True, 'block_reason': detail})}\n\n"
            return

        warnings = detail
        if warnings:
            yield f"data: {json.dumps({'warnings': warnings})}\n\n"

        try:
            await asyncio.wait_for(_sandbox_slots.acquire(), timeout=30)
        except asyncio.TimeoutError:
            yield f"data: {json.dumps({'error': 'Sandbox is busy. Try again in a moment.'})}\n\n"
            return

        timeout  = max(3, min(req.timeout, 30))
        name     = f"sfai-run-{uuid.uuid4().hex[:16]}"
        proc     = None
        cleaned  = False
        pumps    = []
        killed   = False
        kill_why = ""
        stderr_buf = bytearray()
        start    = time.time()

        try:
            proc = await asyncio.create_subprocess_exec(
                *_sandbox_cmd(lang, name, req.code),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                if req.stdin:
                    proc.stdin.write(req.stdin.encode())
                    await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass

            # Read stdout and stderr together so a chatty stderr can't deadlock the run.
            queue: asyncio.Queue = asyncio.Queue()

            async def _pump(stream, tag):
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    await queue.put((tag, chunk))
                await queue.put((tag, None))

            pumps = [asyncio.create_task(_pump(proc.stdout, "out")),
                     asyncio.create_task(_pump(proc.stderr, "err"))]

            decoder  = codecs.getincrementaldecoder("utf-8")(errors="replace")
            loop     = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            total    = 0
            open_streams = 2

            while open_streams:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    killed, kill_why = True, f"exceeded {timeout}s timeout"
                    break
                try:
                    tag, chunk = await asyncio.wait_for(queue.get(), remaining)
                except asyncio.TimeoutError:
                    killed, kill_why = True, f"exceeded {timeout}s timeout"
                    break
                if chunk is None:
                    open_streams -= 1
                    continue
                total += len(chunk)
                if total > SANDBOX_MAX_OUTPUT:
                    killed, kill_why = True, f"output exceeded {SANDBOX_MAX_OUTPUT // 1024} KB"
                    break
                if tag == "out":
                    text = decoder.decode(chunk)
                    if text:
                        yield f"data: {json.dumps({'stdout_chunk': text})}\n\n"
                else:
                    stderr_buf += chunk

            tail = decoder.decode(b"", final=True)
            if tail:
                yield f"data: {json.dumps({'stdout_chunk': tail})}\n\n"

            if killed:
                # Killing the docker CLI does not stop the container; remove it explicitly.
                await _docker_kill(name)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            cleaned = True

            exit_code = proc.returncode if proc.returncode is not None else -1
            stderr = (f"[sandbox] Process killed — {kill_why}" if killed
                      else stderr_buf.decode(errors="replace"))

        except Exception as e:
            logger.warning("sandbox error: %s", e)
            yield f"data: {json.dumps({'error': 'Sandbox failed to run the code.'})}\n\n"
            return
        finally:
            for t in pumps:
                t.cancel()
            if not cleaned:
                # Client disconnected or something failed mid-run: make sure the
                # container dies. Fire-and-forget, since awaiting here may be cancelled.
                if proc is not None and proc.returncode is None:
                    proc.kill()
                task = asyncio.ensure_future(_docker_kill(name))
                _bg_tasks.add(task)
                task.add_done_callback(_bg_tasks.discard)
            _sandbox_slots.release()

        duration_ms = int((time.time() - start) * 1000)
        logger.info("sandbox run: ip=%s lang=%s exit=%d duration=%dms", ip, lang, exit_code, duration_ms)
        yield f"data: {json.dumps({'done': True, 'exit_code': exit_code, 'killed': killed, 'stderr': stderr, 'duration_ms': duration_ms, 'warnings': warnings})}\n\n"

    return sse_response(_gen())


@app.post("/security/stream")
async def security_stream(request: Request, req: SecurityReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    system = f"""{os_ctx(req.os_profile)}
Language: {req.language}

You are CodeIncant Security Scanner. Perform thorough static security analysis of the provided script.

Return ONLY valid JSON with no markdown or backticks:
{{
  "summary": "one-sentence security posture summary",
  "risk_level": "low",
  "score": 8,
  "findings": [
    {{
      "severity": "high",
      "title": "short vulnerability title",
      "description": "detailed description of the issue",
      "line_hint": "line 12: eval $input",
      "remediation": "how to fix this"
    }}
  ],
  "passed": ["check that passed with no issues"]
}}
risk_level must be exactly: low, medium, or high.
score is 0-10 where 10 is perfectly secure and 0 is critically vulnerable.
severity must be exactly: critical, high, medium, low, or info.
Cover: injection, privilege escalation, unsafe file ops, hardcoded secrets, race conditions, network exposure, input validation.
If no issues found, return empty findings array with score 10."""
    user_content = f"Scan this {req.language} script:\n```{req.language}\n{req.code}\n```"
    fallback = {"summary": "", "risk_level": "low", "score": 10, "findings": [], "passed": []}
    return sse_response(_sse_stream(_client(api_key), system, user_content, fallback, max_tokens=2048))


@app.post("/workflow/stream")
async def workflow_stream(request: Request, req: WorkflowReq, api_key: str = Depends(_require_key)):
    await _check_ai_rate(request)
    step_hint = f"Create exactly {req.step_count} steps." if req.step_count > 0 else "Use as many steps as needed (typically 3-7)."
    system = f"""{os_ctx(req.os_profile)}

You are CodeIncant Workflow Builder. Turn a natural-language description into a structured multi-step automation workflow.
{step_hint}

Return ONLY valid JSON with no markdown or backticks:
{{
  "title": "Workflow title",
  "summary": "What this workflow accomplishes",
  "language": "bash",
  "steps": [
    {{
      "title": "Step title",
      "description": "What this step does",
      "script": "the complete script for this step",
      "language": "bash"
    }}
  ],
  "combined_script": "the full workflow as a single runnable script with comments separating steps"
}}
language should match the OS profile (bash for linux/macos/kali, powershell for windows).
Each step script must be complete and independently runnable where possible.
Add error handling (set -euo pipefail for bash, $ErrorActionPreference for powershell) in combined_script."""
    user_content = f"Build a workflow for:\n{req.description}"
    fallback = {"title": "Workflow", "summary": "", "language": "bash", "steps": [], "combined_script": ""}
    return sse_response(_sse_stream(_client(api_key), system, user_content, fallback, max_tokens=4096))
