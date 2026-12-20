"""What a restore into a CloudStack zone may choose from: domains, owners,
networks, templates and offerings.
"""

from __future__ import annotations

import uuid as uuidlib
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..auth.rbac import Permission
from ..auth.security import require_perm
from ..jobs.cloudstack import server_of
from ..virtual_infrastructure import lookup
from ..virtual_infrastructure.cloudstack import Api, CloudStackError
from .errors import errors
from .common import (
    reached_cluster_or_404,
)


router = APIRouter(
    prefix="/api/v1",
    tags=["cloudstack"],
    dependencies=[Depends(require_perm(Permission.ALL_READ))],
    responses=errors(400, 502),
)


class DomainList(BaseModel):
    domains: list[lookup.Domain]


class NetworkList(BaseModel):
    networks: list[lookup.Network]


class OfferingList(BaseModel):
    offerings: list[lookup.Offering]


class TemplateList(BaseModel):
    templates: list[lookup.Template]


_CsId = Annotated[uuidlib.UUID, Query()]


async def _cloudstack(request: Request, cluster: str, ask: Any) -> Any:
    """`ask(api, zone name)` of the CloudStack server zone `cluster` is of."""
    state = request.app.state
    c = reached_cluster_or_404(state, cluster)
    if c.cloudstack is None:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, f"cluster '{cluster}' is not a CloudStack zone"
        )
    cfg = state.config
    try:
        timeout = cfg.config.runner.discovery_timeout
        async with Api(server_of(c, cfg), timeout=timeout) as api:
            return await ask(api, c.cloudstack.zone)
    except (CloudStackError, ValueError) as exc:
        raise HTTPException(
            HTTPStatus.BAD_GATEWAY, f"CloudStack server '{c.cloudstack.server}': {exc}"
        )


_RESTORE = [Depends(require_perm(Permission.RESTORE_RUN))]


def _owner(
    domain: Annotated[uuidlib.UUID | None, Query()] = None,
    account: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
    project: Annotated[uuidlib.UUID | None, Query()] = None,
) -> dict[str, str]:
    """An owner as CloudStack takes it: `domain` and `account`, or `project`;
    without either, the API key's own view."""
    if project is not None:
        return {"projectid": str(project)}
    if domain is not None and account is not None:
        return {"account": account, "domainid": str(domain)}
    if domain is not None or account is not None:
        raise HTTPException(
            HTTPStatus.BAD_REQUEST, "give 'domain' and 'account', or 'project'"
        )
    return {}


_Owner = Annotated[dict[str, str], Depends(_owner)]


@router.get(
    "/clusters/{cluster}/cloudstack/domains",
    response_model=DomainList,
    dependencies=_RESTORE,
)
async def list_cloudstack_domains(request: Request, cluster: str) -> Any:
    """The domains of a zone's CloudStack server, for a restore's `owner`."""
    found = await _cloudstack(request, cluster, lambda api, _: lookup.domains(api))
    return {"domains": found}


@router.get(
    "/clusters/{cluster}/cloudstack/owners",
    response_model=lookup.Owners,
    dependencies=_RESTORE,
)
async def list_cloudstack_owners(request: Request, cluster: str, domain: _CsId) -> Any:
    """The accounts and projects of one domain, for a restore's `owner`."""
    return await _cloudstack(
        request, cluster, lambda api, _: lookup.owners(api, str(domain))
    )


@router.get(
    "/clusters/{cluster}/cloudstack/networks",
    response_model=NetworkList,
    dependencies=_RESTORE,
)
async def list_cloudstack_networks(
    request: Request, cluster: str, owner: _Owner
) -> Any:
    """The zone's networks an owner can put a NIC on: `domain` and `account`,
    or `project`; without either, all the API key sees. These are the valid
    `network` choices of a restore's `nics`."""
    found = await _cloudstack(
        request, cluster, lambda api, zone: lookup.networks(api, zone, owner)
    )
    return {"networks": found}


@router.get(
    "/clusters/{cluster}/cloudstack/templates",
    response_model=TemplateList,
    dependencies=_RESTORE,
)
async def list_cloudstack_templates(
    request: Request, cluster: str, owner: _Owner
) -> Any:
    """The zone's KVM templates an owner can deploy a VM from (`domain` and
    `account`, or `project`): the valid `template` choices of a restore."""
    found = await _cloudstack(
        request, cluster, lambda api, zone: lookup.templates(api, zone, owner)
    )
    return {"templates": found}


@router.get(
    "/clusters/{cluster}/cloudstack/offerings",
    response_model=OfferingList,
    dependencies=_RESTORE,
)
async def list_cloudstack_offerings(request: Request, cluster: str) -> Any:
    """The compute offerings of a zone's CloudStack server, for a restore's
    `offering`."""
    found = await _cloudstack(request, cluster, lambda api, _: lookup.offerings(api))
    return {"offerings": found}
