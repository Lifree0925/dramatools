"""SQLAlchemy 模型聚合；必须显式导入全部模型，Alembic autogenerate 才能发现。

公共模型在 core.models 内，工作流专属模型在 apps.<包>.models；
本模块聚合导出是为了单一入口（migrations/env.py 与外部引用）。
"""

from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.template import Template
from apps.analyze.models.video import Video
from apps.translation.models.translation_knowledge import (
    KnowledgeAlias,
    KnowledgeEvidence,
    KnowledgeItem,
)
from apps.translation.models.translation_output import TaskItem, Translation, WindowQuality
from apps.translation.models.translation_project import (
    Chapter,
    Scene,
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.models.task import Task

__all__ = [
    Card,
    Chapter,
    Debt,
    Hook,
    KnowledgeAlias,
    KnowledgeEvidence,
    KnowledgeItem,
    ModelService,
    ModelSettings,
    Project,
    Scene,
    Show,
    SourceDocument,
    SourceSegment,
    Task,
    TaskItem,
    Template,
    Translation,
    TranslationProject,
    Video,
    WindowQuality,
]
