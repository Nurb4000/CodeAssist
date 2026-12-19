"""API route registration."""
from fastapi import FastAPI


def register_routes(app: FastAPI):
    """Register all API route routers with the FastAPI app."""
    from .agents import router as agents_router
    from .automations import router as automations_router
    from .config import router as config_router
    from .custom_tools import router as custom_tools_router
    from .git import router as git_router
    from .kb_gui import router as kb_router
    from .knowledge import router as knowledge_router
    from .lsp import reload_router as lsp_reload_router
    from .lsp import router as lsp_router
    from .mcp import reload_router as mcp_reload_router
    from .mcp import router as mcp_router
    from .oauth import router as oauth_router
    from .plugins import router as plugins_router
    from .saved_prompts import router as saved_prompts_router
    from .sessions import router as sessions_router
    from .settings import router as settings_router
    from .skills import router as skills_router
    from .subagents import router as subagents_router
    from .tools import router as tools_router

    app.include_router(sessions_router)
    app.include_router(saved_prompts_router)
    app.include_router(config_router)
    app.include_router(automations_router)
    app.include_router(agents_router)
    app.include_router(mcp_router)
    app.include_router(mcp_reload_router)
    app.include_router(skills_router)
    app.include_router(plugins_router)
    app.include_router(lsp_router)
    app.include_router(lsp_reload_router)
    app.include_router(git_router)
    app.include_router(tools_router)
    app.include_router(knowledge_router)
    app.include_router(custom_tools_router)
    app.include_router(kb_router)
    app.include_router(settings_router)
    app.include_router(subagents_router)
    app.include_router(oauth_router)
