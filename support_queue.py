"""Customer support works like a call centre: each waiting chat goes to any free support agent.
An agent is available while a support screen is open. One gunicorn worker, so memory is enough."""
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import func

import models

ONLINE_SECONDS = 90
MAX_CHATS = 3          # busy chats one agent holds at once
QUIET_MINUTES = 15     # a chat the user has left quiet no longer counts as busy
_seen = {}             # agent id -> last time a support screen asked for data
_last_given = {}       # agent id -> when they last received a chat
_skip = {}             # ticket id -> (agent id, until) after "Pass on"
_lock = threading.Lock()


def heartbeat(user_id):
    _seen[user_id] = time.time()


def is_online(user_id):
    return time.time() - _seen.get(user_id, 0) < ONLINE_SECONDS


def first_name(user):
    return (user.full_name or user.username or "Agent").split()[0] if user else "Agent"


def _available(db):
    """Online support staff; admins only step in when no support staff are online."""
    from staff import role_of
    ids = [i for i in list(_seen) if is_online(i)]
    if not ids:
        return []
    staff = [i for i in ids if role_of(db, i) == "support"]
    if staff:
        return staff
    return [u.id for u in db.query(models.User).filter(models.User.id.in_(ids)).all() if u.is_admin]


def _live(db):
    """Open tickets whose chat is with humans, oldest first, each with its last message."""
    T, C, M = models.SupportTicket, models.SupportConversation, models.SupportMessage
    tickets = (db.query(T).join(C, C.id == T.conversation_id)
               .filter(C.status == "human", T.status != "resolved").order_by(T.id).all())
    if not tickets:
        return []
    ids = [r[0] for r in db.query(func.max(M.id))
           .filter(M.conversation_id.in_([t.conversation_id for t in tickets]))
           .group_by(M.conversation_id).all()]
    last = {m.conversation_id: m for m in db.query(M).filter(M.id.in_(ids)).all()} if ids else {}
    return [(t, last.get(t.conversation_id)) for t in tickets]


def dispatch(db):
    with _lock:
        live = _live(db)
        agents = _available(db)
        if not live or not agents:
            return
        recent = datetime.utcnow() - timedelta(minutes=QUIET_MINUTES)
        load = {a: 0 for a in agents}
        for t, m in live:
            if t.assigned_agent_id in load and m and (m.sender_type != "agent" or m.created_at > recent):
                load[t.assigned_agent_id] += 1
        for t, m in live:
            holder = t.assigned_agent_id
            waiting = not m or m.sender_type != "agent"
            if holder and (is_online(holder) or not waiting):
                continue
            skip_id, until = _skip.get(t.id, (None, 0))
            free = [a for a in agents if load[a] < MAX_CHATS and not (a == skip_id and time.time() < until)]
            if not free:
                continue
            agent_id = min(free, key=lambda a: (load[a], _last_given.get(a, 0)))
            agent = db.query(models.User).filter(models.User.id == agent_id).first()
            t.assigned_agent_id = agent_id
            db.add(models.SupportMessage(conversation_id=t.conversation_id, sender_type="system",
                                         content=f"{first_name(agent)} from CREET Support joined the chat."))
            db.commit()
            load[agent_id] += 1
            _last_given[agent_id] = time.time()


def claim(db, ticket, user):
    """Lets this agent act on the chat. Returns the other agent's name if it is theirs."""
    with _lock:
        holder = ticket.assigned_agent_id
        if holder and holder != user.id and is_online(holder) and not user.is_admin:
            return first_name(db.query(models.User).filter(models.User.id == holder).first())
        ticket.assigned_agent_id = user.id
        db.commit()
    return None


def release(db, ticket, user_id):
    with _lock:
        ticket.assigned_agent_id = None
        _skip[ticket.id] = (user_id, time.time() + 300)
        db.commit()


def position(db, ticket):
    """Place in the waiting line, 1 = next."""
    return sum(1 for t, _ in _live(db) if not t.assigned_agent_id and t.id <= ticket.id) or 1
