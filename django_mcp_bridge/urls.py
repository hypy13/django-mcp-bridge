from django.urls import path

from . import views

app_name = "django_mcp_bridge"

urlpatterns = [
    path("", views.index, name="index"),
    path("review/<uuid:preview_id>/", views.review, name="review"),
    path("agent/query/<uuid:query_id>/export/", views.agent_query_export, name="agent_query_export"),
    path("chat/", views.chat, name="chat"),
    path("chat/query/<uuid:query_id>/page/", views.direct_query_page, name="direct_query_page"),
    path("chat/query/<uuid:query_id>/export/", views.direct_query_export, name="direct_query_export"),
    path("chat/upload/", views.chat_upload, name="chat_upload"),
    path("agent/upload/", views.agent_upload, name="agent_upload"),
]
