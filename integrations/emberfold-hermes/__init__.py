from inspect import Parameter, signature

from .engine import EmberfoldEngine, read_config
from .onboarding import configure_parser, handle_cli


def register(ctx):
    register_task = ctx.register_auxiliary_task
    options = {
        "display_name": "Emberfold compression",
        "description": "Tools-disabled, source-cited historical continuity",
    }
    parameters = signature(register_task).parameters
    defaults = {}
    if "inherit_from" in parameters or any(p.kind is Parameter.VAR_KEYWORD for p in parameters.values()):
        options["inherit_from"] = "compression"
    else:
        # Legacy hosts accept route defaults but cannot inherit a named task.
        # Keep the operator's configured compression route and clear fallbacks.
        compression = read_config().get("auxiliary", {}).get("compression", {})
        for field in ("provider", "model", "base_url", "api_key", "timeout", "extra_body"):
            if field in compression:
                defaults[field] = compression[field]
    register_task("emberfold_compression", **options, defaults={**defaults, "fallback_chain": []})
    engine = EmberfoldEngine(llm=getattr(ctx, "llm", None))
    ctx.register_context_engine(engine)
    ctx.register_hook("pre_api_request", engine.observe_request)
    ctx.register_middleware("llm_request", engine.observe_provider_request)
    ctx.register_hook("pre_llm_call", engine.observe_turn_start)
    ctx.register_hook("on_session_end", engine.observe_turn_end)
    ctx.register_hook("pre_auxiliary_call", engine.observe_auxiliary_call)
    ctx.register_cli_command(
        "emberfold", "Set up and inspect Emberfold context continuity", configure_parser,
        handler_fn=lambda args: handle_cli(args, ctx),
    )
