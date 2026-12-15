"""爆剧拆解包的数据模型。"""

from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.template import Template
from apps.analyze.models.video import Video

__all__ = [Card, Debt, Hook, Project, Show, Template, Video]
