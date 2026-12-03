from collections import defaultdict, deque
from typing import Any

from models import Task


def related_tasks(task: Task, db: Any) -> list[Task]:
    tasks = db.query(Task).all()
    tasks_by_id = {candidate.id: candidate for candidate in tasks}
    if task.id not in tasks_by_id:
        tasks_by_id[task.id] = task

    related_ids: dict[str, set[str]] = defaultdict(set)
    for candidate in tasks_by_id.values():
        related_id = candidate.related_task_id
        if not related_id or related_id not in tasks_by_id:
            continue
        related_ids[candidate.id].add(related_id)
        related_ids[related_id].add(candidate.id)

    pending = deque([task.id])
    visited: set[str] = set()
    while pending:
        task_id = pending.popleft()
        if task_id in visited:
            continue
        visited.add(task_id)
        pending.extend(related_ids.get(task_id, ()))

    return [tasks_by_id[task_id] for task_id in sorted(visited)]


def relation_group_id(task: Task, db: Any) -> str | None:
    group = related_tasks(task, db)
    return min((item.id for item in group), default=None) if len(group) > 1 else None


def conversation_tasks(task: Task, db: Any) -> list[Task]:
    tasks = db.query(Task).all()
    tasks_by_id = {candidate.id: candidate for candidate in tasks}
    if task.id not in tasks_by_id:
        tasks_by_id[task.id] = task

    links: dict[str, set[str]] = defaultdict(set)
    shared_group_members: dict[str, list[str]] = defaultdict(list)
    for candidate in tasks_by_id.values():
        related_id = candidate.related_task_id
        if related_id in tasks_by_id and related_id:
            links[candidate.id].add(related_id)
            links[related_id].add(candidate.id)

        parent_id = candidate.parent_task_id or candidate.root_task_id
        if parent_id in tasks_by_id and parent_id != candidate.id:
            links[candidate.id].add(parent_id)
            links[parent_id].add(candidate.id)

        if candidate.shared_task_group_id:
            shared_group_members[candidate.shared_task_group_id].append(candidate.id)

    for members in shared_group_members.values():
        for member in members:
            links[member].update(members)

    pending = deque([task.id])
    visited: set[str] = set()
    while pending:
        task_id = pending.popleft()
        if task_id in visited:
            continue
        visited.add(task_id)
        pending.extend(links.get(task_id, ()))

    return [tasks_by_id[task_id] for task_id in sorted(visited)]


def conversation_group_id(task: Task, db: Any) -> str | None:
    group = conversation_tasks(task, db)
    return min((item.id for item in group), default=None) if len(group) > 1 else None


def conversation_root_id(task: Task, db: Any) -> str:
    group_id = conversation_group_id(task, db) or relation_group_id(task, db)
    return group_id or task.root_task_id or task.parent_task_id or task.id

