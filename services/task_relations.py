from collections import defaultdict, deque
from typing import Any

from models import Task


def _group_map(tasks: list[Task], links: dict[str, set[str]]) -> dict[str, list[Task]]:
    tasks_by_id = {candidate.id: candidate for candidate in tasks}
    groups: dict[str, list[Task]] = {}
    visited: set[str] = set()

    for task_id in tasks_by_id:
        if task_id in visited:
            continue
        pending = deque([task_id])
        group_ids: set[str] = set()
        while pending:
            current_id = pending.popleft()
            if current_id in group_ids or current_id not in tasks_by_id:
                continue
            group_ids.add(current_id)
            pending.extend(links.get(current_id, ()))

        visited.update(group_ids)
        group = [tasks_by_id[item_id] for item_id in sorted(group_ids)]
        for item_id in group_ids:
            groups[item_id] = group

    return groups


def related_task_groups(tasks: list[Task]) -> dict[str, list[Task]]:
    tasks_by_id = {candidate.id: candidate for candidate in tasks}
    links: dict[str, set[str]] = defaultdict(set)
    for candidate in tasks:
        related_id = candidate.related_task_id
        if related_id and related_id in tasks_by_id:
            links[candidate.id].add(related_id)
            links[related_id].add(candidate.id)
    return _group_map(tasks, links)


def conversation_task_groups(tasks: list[Task]) -> dict[str, list[Task]]:
    tasks_by_id = {candidate.id: candidate for candidate in tasks}
    links: dict[str, set[str]] = defaultdict(set)
    shared_group_members: dict[str, list[str]] = defaultdict(list)

    for candidate in tasks:
        related_id = candidate.related_task_id
        if related_id and related_id in tasks_by_id:
            links[candidate.id].add(related_id)
            links[related_id].add(candidate.id)

        parent_id = candidate.parent_task_id or candidate.root_task_id
        if parent_id and parent_id in tasks_by_id and parent_id != candidate.id:
            links[candidate.id].add(parent_id)
            links[parent_id].add(candidate.id)

        if candidate.shared_task_group_id:
            shared_group_members[candidate.shared_task_group_id].append(candidate.id)

    for members in shared_group_members.values():
        for member in members:
            links[member].update(members)

    return _group_map(tasks, links)


def related_tasks(task: Task, db: Any) -> list[Task]:
    tasks = db.query(Task).all()
    return related_task_groups(tasks).get(task.id, [task])


def relation_group_id(task: Task, db: Any) -> str | None:
    group = related_tasks(task, db)
    return min((item.id for item in group), default=None) if len(group) > 1 else None


def conversation_tasks(task: Task, db: Any) -> list[Task]:
    tasks = db.query(Task).all()
    return conversation_task_groups(tasks).get(task.id, [task])


def conversation_group_id(task: Task, db: Any) -> str | None:
    group = conversation_tasks(task, db)
    return min((item.id for item in group), default=None) if len(group) > 1 else None


def conversation_root_id(task: Task, db: Any) -> str:
    group_id = conversation_group_id(task, db) or relation_group_id(task, db)
    return group_id or task.root_task_id or task.parent_task_id or task.id

