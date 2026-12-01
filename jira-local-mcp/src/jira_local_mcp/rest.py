from html import escape
from typing import Annotated

from fastapi import APIRouter, Header
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from .domain import FIELDS, TRANSITIONS, Body, IssueInput, LinkType, Name, Names, Summary
from .store.repository import Store


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Named(Payload):
    name: Name


class Keyed(Payload):
    key: Name


class CreateFields(Payload):
    model_config = ConfigDict(extra="allow")
    project: Keyed
    issuetype: Named
    summary: Summary
    description: str = Field(default="", max_length=32768)
    priority: Named = Field(default_factory=lambda: Named(name="Major"))
    components: list[Named] = Field(default_factory=list, max_length=100)
    labels: Names = Field(default_factory=list)


class Create(Payload):
    fields: CreateFields


class EditFields(Payload):
    model_config = ConfigDict(extra="allow")
    summary: Summary | None = None
    description: str | None = Field(default=None, max_length=32768)
    priority: Named | None = None
    assignee: Named | None = None
    components: list[Named] | None = Field(default=None, max_length=100)
    labels: Names | None = None


class Edit(Payload):
    fields: EditFields


class Comment(Payload):
    body: Body


class Transition(Payload):
    transition: Named
    resolution: Named | None = None
    comment: Body | None = None


class LinkName(Payload):
    name: LinkType


class Link(Payload):
    type: LinkName
    outwardIssue: Keyed
    inwardIssue: Keyed


def routes(store: Store) -> APIRouter:
    router = APIRouter()
    api = APIRouter(prefix="/rest/api/2")
    actor = "rest-bot"

    @api.post("/issue", status_code=201, response_model_exclude_none=True)
    def create(data: Create, idempotency_key: Annotated[Name | None, Header()] = None):
        f = data.fields
        issue = IssueInput(project=f.project.key, issue_type=f.issuetype.name, summary=f.summary,
                           description=f.description, priority=f.priority.name, components=[c.name for c in f.components],
                           labels=f.labels, custom_fields=f.model_extra or {})
        return store.create(issue, actor, idempotency_key).model_dump(exclude_none=True)

    @api.get("/issue/{key}")
    def get(key: str, expand: str = ""):
        return store.get(key, "changelog" in expand.split(",")).model_dump(exclude_none=True)

    @api.put("/issue/{key}")
    def update(key: str, data: Edit):
        return store.update(key, data.fields.model_dump(exclude_unset=True), actor)

    @api.post("/issue/{key}/comment", status_code=201)
    def comment(key: str, data: Comment, idempotency_key: Annotated[Name | None, Header()] = None):
        return store.add_comment(key, data.body, actor, idempotency_key)

    @api.get("/issue/{key}/transitions")
    def transitions(key: str):
        with store.transaction() as db:
            allowed = TRANSITIONS[store.row(db, key)["status"]]
            return {"transitions": [{"name": s, "to": {"name": s}} for s in allowed]}

    @api.post("/issue/{key}/transitions")
    def transition(key: str, data: Transition):
        return store.transition(key, data.transition.name, data.resolution.name if data.resolution else None,
                                data.comment, actor)

    @api.post("/issueLink", status_code=201)
    def link(data: Link):
        return store.link(data.outwardIssue.key, data.inwardIssue.key, data.type.name, actor)

    @api.get("/search", response_model_exclude_none=True)
    def search(jql: str = "", startAt: int = 0, maxResults: int = 50, fields: str | None = None, expand: str = ""):
        return store.search(jql, startAt, maxResults, fields.split(",") if fields is not None else None,
                            "changelog" in expand.split(",")).model_dump(exclude_none=True)

    @api.get("/field")
    def field():
        return FIELDS

    router.include_router(api)

    @router.get("/browse/{key}", response_class=HTMLResponse)
    def browse(key: str):
        issue = store.get(key)
        return (f"<!doctype html><meta charset=utf-8><title>{escape(issue.key)}</title>"
                f"<h1>{escape(issue.key)}: {escape(str(issue.fields['summary']))}</h1>"
                f"<p>{escape(str(issue.fields['description']))}</p>")

    @router.get("/health")
    def health():
        with store.transaction() as db:
            db.execute("SELECT id FROM issues LIMIT 1").fetchone()
        return {"status": "ok", "database": "ok"}

    return router
