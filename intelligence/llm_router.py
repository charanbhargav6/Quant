"""
CRAVE Unified LLM Router
========================
Single shared multi-provider LLM client with automatic fallback, circuit-breaker
cooldowns, and model-list sanitization. Used by:
  - AI Council v2 (provider_registry.py)
  - AI Council v1 (agent_council.py)
  - Jarvis Chat (jarvis_chat.py)
  - Jarvis LLM (jarvis_llm.py)
  - Jarvis Manager (jarvis_manager.py)
  - Trade Autopsy (trade_autopsy.py)
  - Strategy Evolver (strategy_evolver.py)
  - Code Validator (code_validator.py)
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests

log = logging.getLogger("crave.llm_router")

# Models known to be decommissioned or invalid that may linger in older .env files
_INVALID_GROQ_MODELS = {
    "llama-3.1-70b-versatile",
    "llama3-70b-8192",
    "mixtral-8x7b-32768",
    "llama-3.3-70b-versatile",
}

_INVALID_GEMINI_MODELS = {
    "gemini-3.6-flash",
}


class LLMRouterError(RuntimeError):
    """Raised when every configured LLM provider fails or is in cooldown."""


def _key_fp(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:12] if key else ""


def _resolve_gemini_key() -> str:
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if k:
        return k
    ck = os.environ.get("COUNCIL_GEMINI_API_KEY", "").strip()
    if ck.startswith("AIza"):
        return ck
    return ""


def _resolve_groq_key() -> str:
    return (
        os.environ.get("COUNCIL_GROQ_API_KEY", "").strip()
        or os.environ.get("GROQ_API_KEY", "").strip()
    )


def _resolve_openrouter_key() -> str:
    k = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if k:
        return k
    ck = os.environ.get("COUNCIL_GEMINI_API_KEY", "").strip()
    if ck.startswith("sk-or-"):
        return ck
    return ""


def _resolve_openai_key() -> str:
    return (
        os.environ.get("COUNCIL_OPENAI_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )


class LLMRouter:
    """Thread-safe multi-provider LLM router with per-provider circuit breakers."""

    DEFAULT_ORDER = ("gemini", "groq", "openrouter", "openai", "ollama")

    GEMINI_CANDIDATES = (
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemini-3-flash-preview",
        "gemini-flash-latest",
        "gemini-3.5-flash",
        "gemini-2.5-flash",
    )
    GEMINI_CODE_CANDIDATES = (
        "gemini-2.5-flash",
        "gemini-3-flash-preview",
        "gemini-flash-latest",
        "gemini-3.5-flash",
        "gemini-flash-lite-latest",
    )
    GROQ_CANDIDATES = (
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
        "openai/gpt-oss-20b",
    )
    OPENROUTER_CANDIDATES = (
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "baidu/ernie-5.5-flash-preview:free",
        "google/gemma-4-31b-it:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "google/gemma-4-26b-a4b-it:free",
        "nvidia/nemotron-3.5-lightning:free",
    )

    def __init__(self, cooldown_s: float = 180.0):
        self._lock = threading.Lock()
        self._cooldown_s = cooldown_s
        # provider -> {"fp": str, "cooldown_until": float, "last_error": str, "last_model": str, "last_ok": float}
        self._state: Dict[str, dict] = {}

    def _get_state(self, provider: str, fp: str) -> dict:
        with self._lock:
            st = self._state.get(provider)
            if not st or st.get("fp") != fp:
                st = {
                    "fp": fp,
                    "cooldown_until": 0.0,
                    "last_error": "",
                    "last_model": "",
                    "last_ok": 0.0,
                }
                self._state[provider] = st
            return dict(st)

    def _mark_ok(self, provider: str, fp: str, model: str):
        with self._lock:
            self._state[provider] = {
                "fp": fp,
                "cooldown_until": 0.0,
                "last_error": "",
                "last_model": model,
                "last_ok": time.time(),
            }

    def _mark_fail(self, provider: str, fp: str, err: str, cooldown_s: Optional[float] = None):
        cd = self._cooldown_s if cooldown_s is None else cooldown_s
        with self._lock:
            prev = self._state.get(provider, {})
            self._state[provider] = {
                "fp": fp,
                "cooldown_until": time.time() + cd if cd > 0 else 0.0,
                "last_error": err[:240],
                "last_model": prev.get("last_model", ""),
                "last_ok": prev.get("last_ok", 0.0),
            }

    def available_providers(self) -> List[str]:
        avail: List[str] = []
        if _resolve_gemini_key():
            avail.append("gemini")
        if _resolve_groq_key():
            avail.append("groq")
        if _resolve_openrouter_key():
            avail.append("openrouter")
        if _resolve_openai_key():
            avail.append("openai")
        if os.environ.get("ENABLE_OLLAMA", "true").lower() == "true":
            avail.append("ollama")
        return avail

    def provider_status(self) -> Dict[str, dict]:
        now = time.time()
        keys = {
            "gemini": _resolve_gemini_key(),
            "groq": _resolve_groq_key(),
            "openrouter": _resolve_openrouter_key(),
            "openai": _resolve_openai_key(),
            "ollama": os.environ.get("OLLAMA_URL", "http://localhost:11434"),
        }
        out: Dict[str, dict] = {}
        for p, k in keys.items():
            configured = bool(k) if p != "ollama" else (os.environ.get("ENABLE_OLLAMA", "true").lower() == "true")
            st = self._get_state(p, _key_fp(k))
            out[p] = {
                "configured": configured,
                "in_cooldown": st["cooldown_until"] > now,
                "cooldown_remaining_s": max(0, int(st["cooldown_until"] - now)),
                "last_error": st["last_error"],
                "last_model": st["last_model"],
                "last_ok": st["last_ok"],
            }
        return out

    # ── Provider adapters ────────────────────────────────────────────────────

    def _call_gemini(
        self, messages: List[dict], max_tokens: int, temperature: float, timeout: float,
        task: str = "general",
    ) -> Tuple[str, str]:
        key = _resolve_gemini_key()
        if not key:
            raise LLMRouterError("GEMINI_API_KEY not set")
        fp = _key_fp(key)

        env_model = os.environ.get("GEMINI_MODEL", "").strip()
        candidates: List[str] = []
        if task == "code":
            for m in self.GEMINI_CODE_CANDIDATES:
                if m not in candidates:
                    candidates.append(m)
            if env_model and env_model not in _INVALID_GEMINI_MODELS and env_model not in candidates:
                candidates.append(env_model)
        else:
            if env_model and env_model not in _INVALID_GEMINI_MODELS:
                candidates.append(env_model)
            for m in self.GEMINI_CANDIDATES:
                if m not in candidates:
                    candidates.append(m)

        # Convert OpenAI-style messages into Gemini contents + systemInstruction
        sys_parts = [m.get("content", "") for m in messages if m.get("role") == "system" and m.get("content")]
        contents = []
        for m in messages:
            role = m.get("role", "user")
            if role == "system":
                continue
            gem_role = "model" if role == "assistant" else "user"
            contents.append({"role": gem_role, "parts": [{"text": str(m.get("content", ""))}]})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

        # Give thinking/reasoning models room for reasoning + final answer tokens
        eff_max_tokens = max(int(max_tokens or 800), 1400)
        body: dict = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": eff_max_tokens, "temperature": temperature},
        }
        if sys_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}

        errs: List[str] = []
        per_timeout = min(float(timeout), 55.0 if task == "code" else 25.0)
        for model in candidates:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = requests.post(
                    url,
                    json=body,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    timeout=per_timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    cands = data.get("candidates") or []
                    parts = (cands[0].get("content", {}).get("parts") or []) if cands else []
                    answer_parts = [str(p.get("text", "")) for p in parts if not p.get("thought") and p.get("text")]
                    if not answer_parts:
                        answer_parts = [str(p.get("text", "")) for p in parts if p.get("text")]
                    text = "".join(answer_parts).strip()
                    if text:
                        self._mark_ok("gemini", fp, model)
                        return text, model
                    errs.append(f"{model}: empty ({(cands[0].get('finishReason') if cands else 'no_cands')})")
                    continue
                err_txt = resp.text[:140]
                if resp.status_code in (401, 403):
                    self._mark_fail("gemini", fp, f"Auth failed ({resp.status_code}): {err_txt}", cooldown_s=300)
                    raise LLMRouterError(f"Gemini auth error ({resp.status_code}): {err_txt}")
                errs.append(f"{model} HTTP {resp.status_code}")
                if resp.status_code in (400, 404, 429, 500, 503):
                    continue
            except requests.exceptions.Timeout as exc:
                errs.append(f"{model} timeout")
                continue
            except requests.exceptions.RequestException as exc:
                errs.append(f"network error: {exc}")
                break

        summary = " | ".join(errs[-3:]) if errs else "Gemini failed"
        self._mark_fail("gemini", fp, summary, cooldown_s=120)
        raise LLMRouterError(f"Gemini failed ({summary})")

    def _call_groq(
        self, messages: List[dict], max_tokens: int, temperature: float, timeout: float
    ) -> Tuple[str, str]:
        key = _resolve_groq_key()
        if not key:
            raise LLMRouterError("GROQ_API_KEY / COUNCIL_GROQ_API_KEY not set")
        fp = _key_fp(key)

        env_model = os.environ.get("COUNCIL_GROQ_MODEL", "").strip() or os.environ.get("GROQ_MODEL", "").strip()
        candidates: List[str] = []
        if env_model and env_model not in _INVALID_GROQ_MODELS:
            candidates.append(env_model)
        for m in self.GROQ_CANDIDATES:
            if m not in candidates:
                candidates.append(m)

        errs: List[str] = []
        eff_max_tokens = max(int(max_tokens or 800), 1400)
        for model in candidates:
            try:
                resp = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": eff_max_tokens,
                        "temperature": temperature,
                    },
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    msg = resp.json()["choices"][0]["message"]
                    text = (msg.get("content") or "").strip()
                    if not text:
                        text = (msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
                    if text:
                        self._mark_ok("groq", fp, model)
                        return text, model
                    errs.append(f"{model}: empty")
                    continue
                err_txt = resp.text[:140]
                if resp.status_code in (401, 403):
                    self._mark_fail("groq", fp, f"Auth failed ({resp.status_code}): {err_txt}", cooldown_s=300)
                    raise LLMRouterError(f"Groq auth error ({resp.status_code}): {err_txt}")
                errs.append(f"{model} HTTP {resp.status_code}: {err_txt[:90]}")
                if resp.status_code in (400, 404, 429, 503):
                    continue
            except requests.exceptions.Timeout:
                errs.append(f"{model} timeout")
                continue
            except requests.exceptions.RequestException as exc:
                errs.append(f"Groq network error: {exc}")
                break

        summary = " | ".join(errs[-3:]) if errs else "Groq failed"
        self._mark_fail("groq", fp, summary, cooldown_s=90)
        raise LLMRouterError(f"Groq failed ({summary})")

    def _call_openrouter(
        self, messages: List[dict], max_tokens: int, temperature: float, timeout: float
    ) -> Tuple[str, str]:
        key = _resolve_openrouter_key()
        if not key:
            raise LLMRouterError("OPENROUTER_API_KEY not set")
        fp = _key_fp(key)

        base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
        env_model = os.environ.get("OPENROUTER_MODEL", "").strip() or os.environ.get("COUNCIL_GEMINI_MODEL", "").strip()
        _dead_or = {
            "google/gemini-2.0-flash-exp:free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "meta-llama/llama-3.1-8b-instruct:free",
            "deepseek/deepseek-r1:free",
            "qwen/qwen-2.5-72b-instruct:free",
            "mistralai/mistral-7b-instruct:free",
        }
        candidates: List[str] = []
        if env_model and "/" in env_model and env_model not in _dead_or:
            candidates.append(env_model)
        for m in self.OPENROUTER_CANDIDATES:
            if m not in candidates:
                candidates.append(m)

        errs: List[str] = []
        eff_max_tokens = max(int(max_tokens or 800), 1400)
        for model in candidates:
            try:
                resp = requests.post(
                    f"{base}/chat/completions",
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": eff_max_tokens,
                        "temperature": temperature,
                    },
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://crave-quant.local",
                        "X-Title": "CRAVE Quant",
                    },
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    msg = resp.json()["choices"][0]["message"]
                    text = (msg.get("content") or "").strip()
                    if not text:
                        text = (msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
                    if text:
                        self._mark_ok("openrouter", fp, model)
                        return text, model
                    errs.append(f"{model}: empty")
                    continue
                err_txt = resp.text[:140]
                if resp.status_code in (401, 403):
                    self._mark_fail("openrouter", fp, f"Auth failed ({resp.status_code}): {err_txt}", cooldown_s=300)
                    raise LLMRouterError(f"OpenRouter auth error ({resp.status_code}): {err_txt}")
                errs.append(f"{model} HTTP {resp.status_code}")
                if resp.status_code == 429:
                    time.sleep(0.5)
                continue
            except requests.exceptions.Timeout:
                errs.append(f"{model} timeout")
                continue
            except requests.exceptions.RequestException as exc:
                errs.append(f"OpenRouter network error: {exc}")
                break

        summary = " | ".join(errs[-3:]) if errs else "OpenRouter failed"
        self._mark_fail("openrouter", fp, summary, cooldown_s=90)
        raise LLMRouterError(f"OpenRouter failed ({summary})")

    def _call_openai(
        self, messages: List[dict], max_tokens: int, temperature: float, timeout: float
    ) -> Tuple[str, str]:
        key = _resolve_openai_key()
        if not key:
            raise LLMRouterError("OPENAI_API_KEY not set")
        fp = _key_fp(key)

        base = os.environ.get("COUNCIL_OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
        model = os.environ.get("COUNCIL_OPENAI_MODEL", "").strip() or os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
        try:
            resp = requests.post(
                f"{base}/chat/completions",
                json={"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature},
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                timeout=timeout,
            )
            if resp.status_code == 200:
                text = (resp.json()["choices"][0]["message"].get("content") or "").strip()
                if text:
                    self._mark_ok("openai", fp, model)
                    return text, model
                raise LLMRouterError("OpenAI returned empty")
            err = f"OpenAI HTTP {resp.status_code}: {resp.text[:180]}"
            self._mark_fail("openai", fp, err, cooldown_s=300 if resp.status_code in (401, 403, 429) else 90)
            raise LLMRouterError(err)
        except requests.exceptions.RequestException as exc:
            err = f"OpenAI network error: {exc}"
            self._mark_fail("openai", fp, err, cooldown_s=60)
            raise LLMRouterError(err)

    def _call_ollama(
        self, messages: List[dict], max_tokens: int, temperature: float, timeout: float
    ) -> Tuple[str, str]:
        if os.environ.get("ENABLE_OLLAMA", "true").lower() != "true":
            raise LLMRouterError("Ollama disabled")
        base = os.environ.get("OLLAMA_URL", "http://localhost:11434").strip().rstrip("/")
        model = os.environ.get("OLLAMA_MODEL", "qwen2.5:14b").strip()
        fp = _key_fp(base)
        try:
            resp = requests.post(
                f"{base}/api/chat",
                json={
                    "model": model,
                    "messages": messages,
                    "stream": False,
                    "options": {"temperature": temperature, "num_predict": max_tokens},
                },
                timeout=min(timeout, 60.0),
            )
            if resp.status_code == 200:
                text = (resp.json().get("message", {}).get("content") or "").strip()
                if text:
                    self._mark_ok("ollama", fp, model)
                    return text, model
            err = f"Ollama HTTP {resp.status_code}: {resp.text[:150]}"
            self._mark_fail("ollama", fp, err, cooldown_s=120)
            raise LLMRouterError(err)
        except requests.exceptions.RequestException as exc:
            err = f"Ollama unavailable: {exc}"
            self._mark_fail("ollama", fp, err, cooldown_s=120)
            raise LLMRouterError(err)

    # ── Public routing API ───────────────────────────────────────────────────

    def chat(
        self,
        messages: List[dict],
        *,
        max_tokens: int = 800,
        temperature: float = 0.3,
        prefer: Optional[str] = None,
        exclude: Optional[List[str]] = None,
        timeout: float = 30.0,
        respect_cooldown: bool = True,
        task: str = "general",
    ) -> Tuple[str, str, str]:
        """
        Try providers in priority order (prefer -> DEFAULT_ORDER).
        Returns (response_text, provider_name, model_name).
        """
        exclude_set = {e.lower() for e in (exclude or [])}
        order = list(self.DEFAULT_ORDER)
        if prefer and prefer.lower() in order:
            p_low = prefer.lower()
            order = [p_low] + [x for x in order if x != p_low]

        dispatch = {
            "gemini": (self._call_gemini, _resolve_gemini_key),
            "groq": (self._call_groq, _resolve_groq_key),
            "openrouter": (self._call_openrouter, _resolve_openrouter_key),
            "openai": (self._call_openai, _resolve_openai_key),
            "ollama": (self._call_ollama, lambda: "local"),
        }

        errors: List[str] = []
        now = time.time()

        # Pass 1: skip providers in cooldown; Pass 2: if all configured failed/cooled, retry cooldown ones once? No, keep strict cooldown unless none available.
        for name in order:
            if name in exclude_set:
                continue
            fn, key_fn = dispatch[name]
            key = key_fn()
            if name != "ollama" and not key:
                continue
            st = self._get_state(name, _key_fp(key))
            if respect_cooldown and st["cooldown_until"] > now:
                errors.append(f"{name}: cooldown ({st['last_error'] or 'recent failure'})")
                continue
            try:
                if name == "gemini":
                    text, model = fn(messages, max_tokens, temperature, timeout, task=task)
                else:
                    text, model = fn(messages, max_tokens, temperature, timeout)
                return text, name, model
            except LLMRouterError as exc:
                errors.append(str(exc))
            except Exception as exc:
                errors.append(f"{name}: {exc}")

        raise LLMRouterError("All LLM providers failed — " + " | ".join(errors or ["no keys configured"]))

    def chat_simple(
        self,
        prompt: str,
        system: str = "",
        *,
        max_tokens: int = 800,
        temperature: float = 0.3,
        prefer: Optional[str] = None,
        timeout: float = 30.0,
        task: str = "general",
    ) -> Tuple[str, str, str]:
        msgs: List[dict] = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        return self.chat(msgs, max_tokens=max_tokens, temperature=temperature, prefer=prefer, timeout=timeout, task=task)


_router: Optional[LLMRouter] = None


def get_llm_router() -> LLMRouter:
    global _router
    if _router is None:
        _router = LLMRouter()
    return _router
