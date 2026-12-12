from django.urls import path

from . import portal_views, views

urlpatterns = [
    path("", views.map_view, name="map_view"),
    path("tai-khoan/", views.account_view, name="account"),
    path("dashboard/", portal_views.dashboard_view, name="dashboard"),
    # Public API
    path("api/tang/<int:building_id>/", views.floors_by_building, name="public_floors"),
    path("api/phong/<int:floor_id>/",   views.rooms_by_floor,     name="public_rooms"),
    path("api/search/",                 views.map_search,          name="map_search"),
    path("api/thong-ke-xanh/",          views.green_space_stats,   name="green_space_stats"),
    path("api/phan-tich-tiep-can-xanh/", views.green_accessibility, name="green_accessibility"),
    path("api/moi-truong/", views.environment_api, name="environment_api"),
    path("api/moi-truong/tick/", views.environment_tick, name="environment_tick"),
    path("api/tkb/phong/", views.room_schedule_api, name="room_schedule_api"),
    path("api/tkb/phong-dang-hoc/", views.occupied_rooms_api, name="occupied_rooms_api"),
    path("api/gop-y/", views.feedback_api, name="feedback_api"),
    path("anh-gop-y/<int:pk>/", views.feedback_image, name="feedback_image"),
]
