"""services 包：配置管理、持久化、绑定、投递调度、消息调度、向导与自检。"""

from .agent_mail_auth import AgentMailAuth, AgentMailAuthError, get_agent_mail_auth
from .ai_fallback import (
    AI_RULE_NAME,
    AiLocation,
    AiLocationParser,
    parse_ai_response,
)
from .binder import (
    Binder,
    BindError,
    Binding,
    Contact,
    normalize_email,
)
from .config_manager import ConfigIssue, ConfigManager, flatten_schema, load_schema
from .delivery import (
    ChannelStat,
    CircuitBreaker,
    DedupCache,
    DeliveryResult,
    DeliveryService,
    RateLimiter,
)
from .dispatcher import Dispatcher, HandleOutcome
from .doctor import build_doctor_report
from .mail_service import MailService
from .navigation import NavigationService
from .store import JsonStore
from .wizard import SetupWizard

__all__ = [
    "AI_RULE_NAME",
    "AgentMailAuth",
    "AgentMailAuthError",
    "AiLocation",
    "AiLocationParser",
    "BindError",
    "Binder",
    "Binding",
    "ChannelStat",
    "CircuitBreaker",
    "ConfigIssue",
    "ConfigManager",
    "Contact",
    "DedupCache",
    "DeliveryResult",
    "DeliveryService",
    "Dispatcher",
    "HandleOutcome",
    "JsonStore",
    "MailService",
    "NavigationService",
    "RateLimiter",
    "SetupWizard",
    "build_doctor_report",
    "flatten_schema",
    "get_agent_mail_auth",
    "load_schema",
    "normalize_email",
    "parse_ai_response",
]
