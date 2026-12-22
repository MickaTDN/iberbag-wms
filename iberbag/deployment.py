"""Process-level deployment scope. The service profile selects it before boot."""
import os

from fastapi import HTTPException


PROFILE = os.environ.get('WMS_DEPLOYMENT_PROFILE', 'rehearsal')
if PROFILE not in {'rehearsal', 'production-office'}:
    raise RuntimeError('Perfil de instalação DDN desconhecido.')

OFFICE_ONLY = PROFILE == 'production-office'
OFFICE_OWNER_IDS = (1, 2, 3)
OVAR_ID = 1


def context_allowed(context):
    return not OFFICE_ONLY or (
        context.warehouse_id == OVAR_ID
        and context.client_id in OFFICE_OWNER_IDS
        and context.id == context.client_id
    )


def require_rehearsal():
    if OFFICE_ONLY:
        raise HTTPException(404, 'Recurso indisponível neste perfil DDN.')
