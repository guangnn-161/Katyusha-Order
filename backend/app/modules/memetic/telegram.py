"""Only sanitized bot state may cross the Settings boundary."""

import re
from . import contracts
from fastapi import Request

from . import router, endpoint
from app.core.config import get_settings
from app.memetic.launch import checked


@router.get("/telegram/status", responses={200: {"model": contracts.RegularTelegram}})
def status(request: Request):
    def read(rt):
        if not rt.enabled and not get_settings().telegram_enabled:
            return dict(
                available=False,
                linked=False,
                notifications=False,
                state="DISABLED",
                masked_recipient=None,
                revision=0,
                receiver_state="STOPPED",
                last_delivery_state=None,
                reason="REGULAR_DISABLED",
            )
        return checked(rt.call("telegram", {"op": "status"}))

    return endpoint(request, read)


def change(request, op, body):
    def apply(rt):
        if not rt.enabled and not get_settings().telegram_enabled:
            raise PermissionError
        keys = {"command_id", "revision"}
        if op == "notifications":
            keys.add("enabled")
            if type(body.get("enabled")) is not bool:
                raise ValueError
        if (
            set(body) != keys
            or type(body["revision"]) is not int
            or body["revision"] < 0
            or not isinstance(body["command_id"], str)
            or not re.fullmatch("[a-zA-Z0-9_-]{1,100}", body["command_id"])
        ):
            raise ValueError
        return checked(rt.call("telegram", {"op": op, "input": body}))

    return endpoint(request, apply)


@router.post("/telegram/link", responses={200: {"model": contracts.RegularTelegram}})
def link(request: Request, body: contracts.BotChange):
    return change(request, "link", body)


@router.post("/telegram/test", responses={200: {"model": contracts.RegularTelegram}})
def test_card(request: Request, body: contracts.BotChange):
    return change(request, "test", body)


@router.post("/telegram/unlink", responses={200: {"model": contracts.RegularTelegram}})
def unlink(request: Request, body: contracts.BotChange):
    return change(request, "unlink", body)


@router.patch("/telegram/notifications", responses={200: {"model": contracts.RegularTelegram}})
def notifications(request: Request, body: contracts.BotNotificationChange):
    return change(request, "notifications", body)
