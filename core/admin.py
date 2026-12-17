from django import forms
from django.contrib import admin, messages
from django.contrib.auth.models import Group, Permission
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice
from .models import FieldControl, ModuleConfiguration, TechnicalUser
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _
from core.models import UserBusinessAccess
from core.uba_link_types import uba_link_type_choices
from core.cache_control import (
    UnknownCacheAliasError,
    flush_caches,
    list_cache_info,
    resolve_cache_aliases,
)
from .forms import TechnicalUserAdmin, GroupAdmin

admin.site.unregister(Group)

# django-otp's plugin apps register both device models unconditionally. Left
# in place they would be a second way to remove a user's second factor - one
# that needs no right of its own, writes no record and leaves every session
# the lost device opened still running. The guard is for import order: the
# plugin apps load before this module, but nothing here should depend on that.
for _device_model in (TOTPDevice, StaticDevice):
    if admin.site.is_registered(_device_model):
        admin.site.unregister(_device_model)

admin.site.register(FieldControl)
admin.site.register(ModuleConfiguration)
admin.site.register(TechnicalUser, TechnicalUserAdmin)
admin.site.register(Permission)
admin.site.register(Group, GroupAdmin)


class UbaLinkTypeListFilter(admin.SimpleListFilter):
    """Filter on the registered link types rather than on the raw codes stored in rows."""
    title = "link type"
    parameter_name = "link_type"

    def lookups(self, request, model_admin):
        return uba_link_type_choices()

    def queryset(self, request, queryset):
        return queryset.filter(link_type=self.value()) if self.value() else queryset


@admin.register(UserBusinessAccess)
class UserBusinessAccessAdmin(admin.ModelAdmin):
    list_display = ['user', 'link_type', 'content_type', 'object_id', 'date_valid_from', 'date_valid_to', 'active']
    list_filter = [UbaLinkTypeListFilter, 'content_type', 'active']
    search_fields = ['user__username', 'object_id']
    raw_id_fields = ['user', 'content_type']

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        """
        Turn link_type into a picker fed by the registry (core.uba_link_types). Done
        here rather than with `choices` on the model field: a module registering a new
        type would otherwise make makemigrations emit a migration.
        """
        if db_field.name == "link_type":
            kwargs["widget"] = forms.Select(choices=[("", "---------")] + uba_link_type_choices())
        return super().formfield_for_dbfield(db_field, request, **kwargs)


def cache_flush_view(request):
    """Admin page to flush all configured caches or selected aliases."""
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "flush_all":
            aliases = None
        else:
            aliases = request.POST.getlist("aliases")
            if not aliases:
                messages.error(request, _("Select at least one cache to flush."))
                return HttpResponseRedirect(request.path)
        try:
            resolved = resolve_cache_aliases(aliases)
        except UnknownCacheAliasError as exc:
            messages.error(request, str(exc))
            return HttpResponseRedirect(request.path)

        flushed, errors = flush_caches(resolved)
        if flushed:
            messages.success(
                request,
                _("Flushed cache(s): %(aliases)s")
                % {"aliases": ", ".join(flushed)},
            )
        for alias, message in errors:
            messages.error(
                request,
                _("Failed to flush cache '%(alias)s': %(message)s")
                % {"alias": alias, "message": message},
            )
        return HttpResponseRedirect(request.path)

    context = {
        **admin.site.each_context(request),
        "title": _("Caches"),
        "caches": list_cache_info(),
        "opts": {
            "app_label": "core",
            "app_config": {"verbose_name": "Core"},
        },
    }
    return TemplateResponse(request, "admin/core/cache_flush.html", context)


def _register_cache_flush_admin():
    if getattr(admin.site, "_core_cache_flush_registered", False):
        return
    admin.site._core_cache_flush_registered = True

    original_get_urls = admin.site.get_urls
    original_get_app_list = admin.site.get_app_list

    def get_urls():
        custom = [
            path(
                "core/cache/",
                admin.site.admin_view(cache_flush_view),
                name="core_cache_flush",
            ),
        ]
        return custom + original_get_urls()

    def get_app_list(request, app_label=None):
        app_list = original_get_app_list(request, app_label=app_label)
        if not getattr(request.user, "is_staff", False):
            return app_list
        if app_label is not None and app_label != "core":
            return app_list

        cache_model = {
            "name": str(_("Caches")),
            "object_name": "Cache",
            "perms": {
                "add": False,
                "change": True,
                "delete": False,
                "view": True,
            },
            "admin_url": reverse("admin:core_cache_flush"),
            "add_url": None,
            "view_only": False,
        }
        for app in app_list:
            if app.get("app_label") == "core":
                if not any(m.get("object_name") == "Cache" for m in app.get("models", [])):
                    app.setdefault("models", []).append(cache_model)
                return app_list
        app_list.append(
            {
                "name": "Core",
                "app_label": "core",
                "app_url": reverse("admin:app_list", args=("core",)),
                "has_module_perms": True,
                "models": [cache_model],
            }
        )
        return app_list

    admin.site.get_urls = get_urls
    admin.site.get_app_list = get_app_list


_register_cache_flush_admin()
