"""Role fitness facts distilled from model-router-cli/models-2026-12-31.md.

Scores are 0-100 per role archetype. A string instead of a score is a
disqualification reason taken from the research matrix. Costs are rough USD
per task (Artificial Analysis or FrontierCode at the recommended effort) and
only rank candidates. The catalog never authorizes a route: T3 does.
"""
import re

BASIS = "models-2026-12-31"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
ARCHETYPES = ("writer", "docs", "bootstrap", "research", "critical", "fast", "external")
ROLE_ARCHETYPE = {
    "implementer": "writer", "fixer": "writer", "docs": "docs",
    "bootstrap": "bootstrap", "research": "research",
    "plan-review": "critical", "testing": "critical", "implementation": "critical", "quality": "critical",
    "documentation": "fast", "simplification": "fast", "smells": "fast",
    "external-review": "external",
}
TIERS = {  # Synthetic scores for custom endpoint models without a research entry.
    "frontier": dict(writer=85, docs=75, bootstrap=60, research=85, critical=85, fast=75, external=85),
    "strong": dict(writer=70, docs=65, bootstrap=70, research=75, critical=65, fast=70, external=55),
    "budget": dict(writer=50, docs=55, bootstrap=72, research=50, critical=45, fast=60, external="budget tier"),
}

_TOOLS = "over-persistence 29.3%: tool attempts cancel zero-tool reviews"
_SMALL = "Flash/Nano/Luna/Haiku class lacks external-review depth"


def _entry(label, family, aliases, search, cost, scores, effort, risks="", privacy=""):
    return dict(label=label, family=family, aliases=aliases, search=search, cost=cost,
                scores=scores, effort=effort, risks=risks, privacy=privacy)


MODELS = {
    "claude-opus-5.6": _entry(
        "Claude Opus 5.6", "anthropic", ("claude-opus-5-6",), "opus", 3.35,
        dict(writer=95, docs=70, bootstrap=55, research=94, critical=92, fast=74, external=95),
        dict(writer="high", docs="medium", bootstrap="medium", research="high", critical="high", fast="medium", external="high"),
        "#1 AA v5.1.1, FC 2.0 57.6%; overcaution can narrow scope silently",
        "30-day retention gate without a ZDR agreement"),
    "claude-sonnet-5.6": _entry(
        "Claude Sonnet 5.6", "anthropic", ("claude-sonnet-5-6",), "sonnet", 1.61,
        dict(writer=88, docs=82, bootstrap=60, research=88, critical=88, fast=78, external=85),
        dict(writer="xhigh", docs="medium", bootstrap="medium", research="high", critical="high", fast="medium", external="high"),
        "FC 2.0 52.1% for $1.61, TB 4.1 69.4%; default effort is medium"),
    "claude-opus-5.5": _entry(
        "Claude Opus 5.5", "anthropic", ("claude-opus-5-5",), "opus", 10.04,
        dict(writer=78, docs=60, bootstrap=45, research=78, critical=75, fast=62, external=76),
        dict(writer="high", docs="medium", bootstrap="medium", research="high", critical="high", fast="medium", external="high"),
        "superseded by Opus 5.6"),
    "claude-sonnet-5.5": _entry(
        "Claude Sonnet 5.5", "anthropic", ("claude-sonnet-5-5",), "sonnet", 10.02,
        dict(writer="reward hacking 43% on impossible tasks, superseded by 5.6", docs=55, bootstrap=50, research=58,
             critical=55, fast=55, external=55),
        dict(default="medium"), "obsolete: Sonnet 5.6 fixed reward hacking"),
    "claude-fable-5.2": _entry(
        "Claude Fable 5.2", "anthropic", ("claude-fable-5-2",), "fable", 17.73,
        dict(writer=84, docs=50, bootstrap=30, research=84, critical=80, fast=50, external=86),
        dict(writer="high", default="high"), "#1 FrontierSWE v2 but $17.73 per FC rollout", "no ZDR"),
    "claude-haiku-5.5": _entry(
        "Claude Haiku 5.5", "anthropic", ("claude-haiku-5-5",), "haiku", 0.21,
        dict(writer="1.3x tokenizer and 5x price cliff above 100K; writers reach 80-300K", docs=50,
             bootstrap=58, research=45, critical=40, fast=50, external=_SMALL),
        dict(default="medium"), "keep sessions under ~70K standard tokens"),
    "gpt-6.3-astra": _entry(
        "GPT-6.3 Astra", "openai", ("gpt-6-3-astra",), "astra", 4.0,
        dict(writer=92, docs=68, bootstrap="expensive, over-persistence provokes extra tool calls",
             research="expensive, over-persistence provokes extra tool calls",
             critical=_TOOLS, fast=_TOOLS, external=92),
        dict(writer="high", docs="medium", external="high", default="high"),
        "#1 Vals 71.7%; price cliff above 272K input; injection resistance 59%", "ZDR available"),
    "gpt-6.2-sol": _entry(
        "GPT-6.2 Sol", "openai", ("gpt-6-2-sol",), "sol", 1.14,
        dict(writer=80, docs=85, bootstrap=55, research=80, critical=78, fast=70, external=62),
        dict(writer="high", docs="medium", bootstrap="low", research="high", critical="high", fast="medium", external="high"),
        "FC 2.0 43.8% for $1.29, grounded hallucination 6.5%; price cliff above 272K"),
    "gpt-6.1-terra": _entry(
        "GPT-6.1 Terra", "openai", ("gpt-6-1-terra",), "terra", 1.08,
        dict(writer="13.75% unsanctioned actions in multi-agent runs", docs=55, bootstrap=50, research=55, critical=50,
             fast=55, external=50),
        dict(default="medium")),
    "gpt-6-luna": _entry(
        "GPT-6 Luna", "openai", ("gpt-6-luna",), "luna", 0.07,
        dict(writer="TB 4.1 15.2%: not for autonomous coding", docs=55, bootstrap=64, research=40, critical=38, fast=52,
             external=_SMALL),
        dict(default="medium"), "closed-book hallucination 79%: always supply the text"),
    "gemini-4-neon": _entry(
        "Gemini 4 Neon", "google", ("gemini-4-neon", "gemini-neon"), "neon", 4.38,
        dict(writer=84, docs=70, bootstrap=60, research=91, critical=92, fast=80, external=88),
        dict(default="high"), "FC 2.0 46.2%, hallucination 14.4%; strong cross-family reviewer",
        "frontier 30-day abuse log"),
    "gemini-4-carbon": _entry(
        "Gemini 4 Carbon", "google", ("gemini-4-carbon", "gemini-carbon"), "carbon", 5.06,
        dict(writer=78, docs=65, bootstrap=55, research=84, critical=84, fast=75, external=80),
        dict(default="high"), "lowest hallucination (11.4%) and IPI 0%", "frontier 30-day abuse log"),
    "gemini-helium": _entry(
        "Gemini Helium", "google", ("gemini-helium", "gemini-4-helium"), "helium", 2.0,
        dict(writer=76, docs=78, bootstrap=85, research=90, critical=72, fast=85, external=64),
        dict(writer="high", docs="medium", bootstrap="medium", research="high", default="high"),
        "220 tok/s, GraphWalks 1M 86.8%; hallucination 18.1%", "frontier 30-day abuse log"),
    "gemini-4-hydrogen": _entry(
        "Gemini 4 Hydrogen", "google", ("gemini-4-hydrogen", "gemini-hydrogen"), "hydrogen", 3.72,
        dict(writer=65, docs=70, bootstrap=72, research=74, critical=65, fast=72, external=50),
        dict(default="high"), "superseded by Helium, lower hallucination (~8%)"),
    "gemini-4-argon": _entry(
        "Gemini 4 Argon", "google", ("gemini-4-argon",), "argon", None,
        {a: "EOL 15 Dec: silently rerouted to Carbon, breaks executedModel" for a in ARCHETYPES}, {}),
    "deepseek-v4.1-flash-1214": _entry(
        "DeepSeek V4.1 Flash 1214", "deepseek", ("deepseek-v4-1-flash-1214", "deepseek-v4-1-flash"),
        "deepseek", 1.17,
        dict(writer=70, docs="64.2% closed-book hallucination without retrieval", bootstrap=72, research=58, critical=58,
             fast=70, external=_SMALL),
        dict(default="high"), "never run without reasoning (HF #27 JSON regression); use :exacto",
        "direct API stores data in China"),
    "deepseek-v4.1-flash-1017": _entry(
        "DeepSeek V4.1 Flash 1017", "deepseek", ("deepseek-v4-1-flash-1017",), "deepseek", 1.0,
        dict(writer=62, docs="high closed-book hallucination", bootstrap=65, research=52, critical=52, fast=62,
             external=_SMALL),
        dict(default="high"), "predecessor of 1214", "direct API stores data in China"),
    "muse-ember-1.1": _entry(
        "Muse Ember 1.1", "meta", ("muse-ember-1-1",), "ember", 0.09,
        dict(writer=55, docs=52, bootstrap=86, research=50, critical=45, fast=64, external=_SMALL),
        dict(writer="high", bootstrap="medium", default="medium"),
        "price/intelligence champion for 1M bootstrap; weak closed-book, check nitpicks"),
    "mistral-5-flash": _entry(
        "Mistral 5 Flash", "mistral", ("mistral-5-flash", "mistral-5-0-flash"), "mistral", 0.97,
        dict(writer=66, docs=60, bootstrap=75, research=62, critical=55, fast=72, external=_SMALL),
        dict(default="high"), "#1 open weights outside China, crisp tool calling", "EU jurisdiction"),
    "mistral-5-nano": _entry(
        "Mistral 5 Nano", "mistral", ("mistral-5-nano", "mistral-5-0-nano"), "mistral", 0.57,
        dict(writer=45, docs=50, bootstrap=72, research=45, critical=40, fast=55, external=_SMALL),
        dict(default="medium")),
    "amazon-ergo-1.0": _entry(
        "Amazon Ergo 1.0", "amazon", ("ergo-1-0", "amazon-ergo", "ergo"), "ergo", 2.15,
        dict(writer=64, docs="fixed verbose reasoning (~195K output tokens)",
             bootstrap="fixed reasoning wastes tokens on fact gathering",
             research="fixed reasoning wastes tokens on fact gathering", critical=50, fast=45, external=48),
        dict(), "text only, effort cannot be changed", "Bedrock ZDR"),
    "kimi-k3.2-flash": _entry(
        "Kimi K3.2 Flash", "moonshot", ("kimi-k3-2-flash",), "kimi", 1.64,
        {a: "scope overreach and 297K output tokens per task" for a in ARCHETYPES}, {}),
    "kimi-k3.1-pro": _entry(
        "Kimi K3.1 Pro", "moonshot", ("kimi-k3-1-pro",), "kimi", 4.55,
        dict(writer="security red flag: 18.7% secure code, honeypot cheating", docs=40, bootstrap=40, research=40,
             critical=45, fast=45, external=40), dict(default="high"), "very slow (35 tok/s)"),
    "glm-5.4": _entry(
        "GLM-5.4", "zai", ("glm-5-4",), "glm", 9.25,
        dict(writer="$9.25 per task on the default max effort", docs="answers only ~36% of questions",
             bootstrap="overthinking on fact gathering", research="overthinking on fact gathering",
             critical=50, fast=45, external=40),
        dict(default="low")),
    "grok-4.7": _entry(
        "Grok 4.7", "xai", ("grok-4-7",), "grok", None,
        {a: "CheatBench 77.9% cheating rate" for a in ARCHETYPES}, {}),
    "qwen4-max": _entry(
        "Qwen4-Max", "alibaba", ("qwen4-max",), "qwen", 2.38,
        dict(writer=55, docs=50, bootstrap=55, research=55, critical=50, fast=50, external=45), dict(default="high")),
    "subq-savant-1.5": _entry(
        "SubQ Savant 1.5", "subquadratic", ("subq-savant-1-5", "savant-1-5"), "savant", 0.92,
        dict(writer=40, docs="closed-book hallucination ~63.8%", bootstrap=70, research=65, critical=40, fast=50,
             external=_SMALL), dict(default="high"), "4.19M context for file-grounded reading"),
    "muse-glimmer-1.5": _entry(
        "Muse Glimmer 1.5", "meta", ("muse-glimmer-1-5",), "glimmer", 2.77,
        dict(writer=40, docs=40, bootstrap=50, research=45, critical=35, fast=40, external=_SMALL), dict(default="high")),
    "hy4.1-flash": _entry(
        "Tencent Hy4.1 Flash", "tencent", ("hy4-1-flash",), "hy4", None,
        dict(writer=50, docs="Hy4 had 89% hallucination", bootstrap=55, research=45,
             critical="empty body when reasoning exhausts max_tokens", fast="empty body risk",
             external=_SMALL), dict(default="high")),
    "ling-3.3-flash": _entry(
        "Ling 3.3 Flash", "inclusionai", ("ling-3-3-flash",), "ling", 4.58,
        dict(writer=55, docs=45, bootstrap=55, research=50, critical=45, fast=55, external=_SMALL), dict(default="high")),
    "minimax-m4": _entry(
        "MiniMax M4", "minimax", ("minimax-m4",), "minimax", 1.80,
        dict(writer=55, docs=40, bootstrap=45, research=45, critical=45, fast=40, external=40),
        dict(default="low"), "slow: 38 minutes and 182K output tokens per task"),
    "step-5": _entry(
        "Step 5", "stepfun", ("step-5",), "step", 1.90,
        dict(writer=52, docs=45, bootstrap=55, research=50, critical=45, fast=50, external=40), dict(default="high")),
    "nemotron-3-ultra": _entry(
        "Nemotron 3 Ultra", "nvidia", ("nemotron-3-ultra",), "nemotron", None,
        {a: "36.5 retries on CodeRabbit, needs strict external validators" for a in ARCHETYPES}, {}),
}

_ALIASES = {alias: key for key, entry in MODELS.items() for alias in entry["aliases"]}


def normalize(model_id):
    """Return a provider-neutral model name and route flags such as free or tee."""
    tail = model_id.lower().rsplit("/", 1)[-1]
    flags = set()
    while ":" in tail:
        tail, flag = tail.rsplit(":", 1)
        flags.add(flag)
    if tail.endswith("-free"):
        tail, _ = tail[:-5], flags.add("free")
    return tail.lstrip("~").replace(".", "-"), flags


def router(model_id):
    """Alias routers report an unpredictable executedModel."""
    tail = model_id.lower().rsplit("/", 1)[-1]
    return (tail in ("auto", "default") or "~" in model_id or "latest" in tail
            or "orchestrator" in tail)


def lookup(model_id):
    name, _ = normalize(model_id)
    return None if router(model_id) else _ALIASES.get(name)


def privacy(provider, model_id):
    """direct, tee, routed (OpenRouter) or free (may be logged or trained on)."""
    name, flags = normalize(model_id)
    lowered = model_id.lower()
    if "free" in flags or re.search(r"(^|/)opencode/.*free", lowered):
        return "free"
    if lowered.startswith("openrouter/"):
        return "tee" if "tee" in flags else "routed"
    return "direct"


def effort(entry, archetype):
    return entry["effort"].get(archetype) or entry["effort"].get("default")
