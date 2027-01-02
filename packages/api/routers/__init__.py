# API routers init
from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI

from packages.api.routers.agents import router as agent_router
from packages.api.routers.analytics import router as analytics_router
from packages.api.routers.api_keys import router as api_key_router
from packages.api.routers.auth import router as auth_router
from packages.api.routers.chat import router as chat_router
from packages.api.routers.conversations import router as conversation_router
from packages.api.routers.documents import router as document_router
from packages.api.routers.feature_flags import router as feature_flag_router
from packages.api.routers.feedback import router as feedback_router
from packages.api.routers.health import router as health_router
from packages.api.routers.knowledge_bases import router as knowledge_base_router
from packages.api.routers.knowledge_sources import router as knowledge_sources_router
from packages.api.routers.knowledge_sources import webhook_router as source_webhook_router
from packages.api.routers.memories import router as memory_router
from packages.api.routers.metrics import router as metrics_router
from packages.api.routers.models import router as model_router
from packages.api.routers.observability import router as observability_router
from packages.api.routers.platform_settings import router as platform_settings_router
from packages.api.routers.prompts import router as prompt_router
from packages.api.routers.retrieval_logs import router as retrieval_logs_router
from packages.api.routers.retrieval_settings import router as retrieval_settings_router
from packages.api.routers.search import router as search_router
from packages.api.routers.tenants import router as tenant_router
from packages.api.routers.tools import router as tool_router
from packages.api.routers.upload_jobs import router as upload_job_router
from packages.api.routers.usage import router as usage_router
from packages.api.routers.users import router as user_router
from packages.api.routers.widget import router as widget_router
from packages.api.security import get_bearer_token, get_tenant_id

api_router = APIRouter(
        prefix="/api/v1",
        dependencies=[
            Depends(get_tenant_id),
            Depends(get_bearer_token),
        ],
    )

# api_router = APIRouter(prefix="/api/v1")

api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(chat_router)
api_router.include_router(conversation_router)
api_router.include_router(memory_router)
api_router.include_router(document_router)
api_router.include_router(knowledge_base_router)
api_router.include_router(search_router)
api_router.include_router(agent_router)
api_router.include_router(api_key_router)
api_router.include_router(model_router)
api_router.include_router(prompt_router)
api_router.include_router(tool_router)
api_router.include_router(feedback_router)
api_router.include_router(upload_job_router)
api_router.include_router(metrics_router)
api_router.include_router(usage_router)
api_router.include_router(retrieval_logs_router)
api_router.include_router(knowledge_sources_router)
api_router.include_router(source_webhook_router)
api_router.include_router(retrieval_settings_router)
api_router.include_router(observability_router)
api_router.include_router(analytics_router)
api_router.include_router(feature_flag_router)
api_router.include_router(tenant_router)
api_router.include_router(user_router)
api_router.include_router(widget_router)
api_router.include_router(platform_settings_router)


def register_routers(app: FastAPI) -> None:
    """
    Register all application routers.
    """
    app.include_router(api_router)
