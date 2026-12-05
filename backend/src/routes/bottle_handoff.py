"""残签瓶片配对交班接口：建袋、认瓶记录、签收、回读所选片号与最坏配对。"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.enums import Role
from src.principal import current_user, require
from src.schemas.bottle_handoff import (
    BottleBagCreate,
    BottleBagDetail,
    BottleBagItem,
    RecognitionInput,
    SignOffInput,
)
from src.services import bottle_handoff as service

router = APIRouter(prefix="/bottle-bags", tags=["Bottle label handoff"])


@router.post("", response_model=BottleBagDetail, status_code=201)
def create_bag(data: BottleBagCreate, user=Depends(require(Role.ANALYST))):
    """导入一袋残签瓶片（瓶实测值 + 片堆叠估值 + 残签候选），并给出首次挑选。"""
    return service.create_bag(data, user["id"])


@router.get("", response_model=list[BottleBagItem])
def list_bags(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return service.list_bags(limit, offset)


@router.get("/{bag_id}", response_model=BottleBagDetail)
def get_bag(bag_id: UUID, _user=Depends(current_user)):
    return service.get_bag(bag_id)


@router.get("/{bag_id}/handoff")
def read_handoff(bag_id: UUID, _user=Depends(current_user)):
    """交班岗回读：所选片号、已签收片、当前候选范围与最坏那次配对。"""
    return service.handoff_view(bag_id)


@router.get("/{bag_id}/events")
def read_events(bag_id: UUID, _user=Depends(current_user)):
    """按到达顺序返回事件流（领域回读时按确认先后重排）。"""
    return {"bag_id": str(bag_id), "events": service.list_events(bag_id)}


@router.post("/{bag_id}/recognitions", response_model=BottleBagDetail)
def add_recognition(
    bag_id: UUID,
    data: RecognitionInput,
    user=Depends(require(Role.ANALYST)),
):
    """追加一条认瓶记录；晚到记录以交集收窄候选范围并立即重挑。"""
    return service.add_recognition(bag_id, data, user["id"])


@router.post("/{bag_id}/sign-offs", response_model=BottleBagDetail)
def add_signoff(
    bag_id: UUID,
    data: SignOffInput,
    user=Depends(require(Role.REVIEWER)),
):
    """签收片号；已签收片在后续任何重挑中都作为钉选保留。"""
    return service.add_signoff(bag_id, data, user["id"])


@router.post("/{bag_id}/reselect", response_model=BottleBagDetail)
def reselect(bag_id: UUID, _user=Depends(current_user)):
    """按当前事件日志确定性重算交班结果。"""
    return service.reselect(bag_id)
