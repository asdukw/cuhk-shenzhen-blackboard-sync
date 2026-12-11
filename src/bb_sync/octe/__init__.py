"""OCTE（课程与教学评估）相关实现。

与 Blackboard 不同，OCTE 是独立站点（``octe.cuhk.edu.cn``），前端是
yudao 体系的 SPA，数据接口在 ``/admin-api/cte/**``。这里只做最薄的一层：
在已登录的浏览器上下文里拿 access token，再用同源请求读写接口。
"""

from bb_sync.octe.client import CteClient
from bb_sync.octe.survey import SurveyProfile, build_answer

__all__ = ["CteClient", "SurveyProfile", "build_answer"]
