"""Office hours booking (slots, booking rules, cancellations, no-shows, reminders) and the Trends page.

Office hours: students book only their own tutor's free slots, need a topic, can hold at most two upcoming
bookings; cancelling frees the slot; tutors add repeating slots (overlaps skipped) and need a reason to cancel a
booked one; unmarked past bookings become a follow-up; the 2-hour reminder fires once; the .ics download is private.
Trends: the page and CSV render for staff only, tutors stay scoped to their students, and the weekly figures match
the classes, tickets and office hours in the demo seed.

The `app` and `users` fixtures are imported from test_e2e. They are module-scoped, so this file gets its own fresh
temp database with the demo seed and its own signed-in clients. Tests share that database and run in file order.
"""
from luxbound import trends
from luxbound.rules import run_rules
from luxbound.timeutil import HOUR, iso, parse, utcnow
from test_e2e import Client, app, local_in, q, text, user_id, users  # noqa: F401  (fixtures)

OH = "/office-hours"


def free_slot(tutor_email, nth=0):
    """The id of a tutor's `nth` earliest future open slot that nobody has booked."""
    # Free = open, in the future, and no booking on it except cancelled ones.
    rows = q("""SELECT sl.id FROM office_slots sl JOIN users t ON t.id = sl.tutor_id
                WHERE t.email = ? AND sl.status = 'open' AND sl.starts_at > ?
                AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.slot_id = sl.id AND b.status != 'cancelled')
                ORDER BY sl.starts_at LIMIT 1 OFFSET ?""", tutor_email, iso(utcnow()), nth)
    return rows["id"]


def booking_of(email):
    """A student's most recent active (booked) booking, or None."""
    return q("""SELECT b.* FROM bookings b JOIN users u ON u.id = b.student_id
                WHERE u.email = ? AND b.status = 'booked' ORDER BY b.id DESC""", email)


# ── Office hours ────────────────────────────────────────────────────────────────────────
def test_student_books_their_tutor_and_both_are_told(app, users):
    """Achieng books David about her open ticket (pre-selected via ?ticket=): both are notified and David sees the
    topic and ticket link. Kevin can't take the same slot, and Grace can't book a tutor who isn't hers.
    """
    page = text(users["achieng"].get(OH))
    assert "David Mbogo" in page and "Book this slot" in page
    slot = free_slot("david@luxdevhq.test")
    tid = q("SELECT id FROM tickets WHERE student_id = ? AND status != 'resolved'", user_id("achieng@students.test"))["id"]
    assert f'value="{tid}" selected' in text(users["achieng"].get(f"{OH}?ticket={tid}"))
    r = users["achieng"].post(f"{OH}/book", {"slot_id": slot, "topic": "My \\copy import", "ticket_id": tid}, OH)
    assert r.status_code == 302
    b = booking_of("achieng@students.test")
    assert b["slot_id"] == slot and b["ticket_id"] == tid
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND dedupe_key = ?", user_id("achieng@students.test"), f"oh-booked:{b['id']}")
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND dedupe_key = ?", user_id("david@luxdevhq.test"), f"oh-new:{b['id']}")
    # The tutor sees it, with the topic and the linked ticket.
    staff = text(users["david"].get(OH))
    assert "Achieng" in staff and "My \\copy import" in staff and f"/support/{tid}" in staff
    # Kevin (same tutor) can't take the same slot; Grace (Wanjiru’s student) can't book David at all.
    users["kevin"].post(f"{OH}/book", {"slot_id": slot, "topic": "Joins"}, OH)
    assert not booking_of("kevin@students.test")
    users["grace"].post(f"{OH}/book", {"slot_id": free_slot("david@luxdevhq.test"), "topic": "Help"}, OH)
    assert not booking_of("grace@students.test")
    assert "own tutor" in text(users["grace"].get(OH))


def test_a_topic_is_required_and_two_upcoming_bookings_is_the_limit(app, users):
    """A blank topic is refused; a third upcoming booking is refused and the page explains the limit."""
    k = users["kevin"]
    k.post(f"{OH}/book", {"slot_id": free_slot("david@luxdevhq.test"), "topic": "  "}, OH)
    assert not booking_of("kevin@students.test")
    for i in range(2):
        k.post(f"{OH}/book", {"slot_id": free_slot("david@luxdevhq.test"), "topic": f"Catch-up part {i + 1}"}, OH)
    assert q("SELECT COUNT(*) AS n FROM bookings b WHERE student_id = ? AND status = 'booked'", user_id("kevin@students.test"))["n"] == 2
    k.post(f"{OH}/book", {"slot_id": free_slot("david@luxdevhq.test"), "topic": "One more"}, OH)
    assert q("SELECT COUNT(*) AS n FROM bookings b WHERE student_id = ? AND status = 'booked'", user_id("kevin@students.test"))["n"] == 2
    assert "the most you can hold" in text(k.get(OH))


def test_student_cancels_and_the_slot_opens_again(app, users):
    """Only the booked student can cancel their booking; the tutor is told and the slot is free again."""
    b = booking_of("kevin@students.test")
    # Another student can't cancel it.
    assert users["achieng"].post(f"{OH}/bookings/{b['id']}/cancel", {}, OH).status_code == 404
    users["kevin"].post(f"{OH}/bookings/{b['id']}/cancel", {}, OH)
    assert q("SELECT status FROM bookings WHERE id = ?", b["id"])["status"] == "cancelled"
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title LIKE 'Cancelled: Kevin%'", user_id("david@luxdevhq.test"))
    assert free_slot("david@luxdevhq.test") <= b["slot_id"]  # free again (earliest free slot is this one or earlier)


def test_tutor_adds_weekly_slots_and_cancels_a_booked_one_with_a_reason(app, users):
    """Two weeks of 10:00–11:00 in 30-minute slots make four slots; adding them again skips the overlaps; an end before
    the start is an error; students can't add slots. Cancelling a booked slot needs a reason, other tutors can't do it,
    and the student gets the reason.
    """
    d = users["david"]
    day = local_in(12)[:10]
    d.post(f"{OH}/slots", {"day": day, "start": "10:00", "end": "11:00", "length": "30", "weeks": "2",
                           "location": "Room 2"}, OH)
    made = q("SELECT COUNT(*) AS n FROM office_slots WHERE location = 'Room 2'")["n"]
    assert made == 4
    d.post(f"{OH}/slots", {"day": day, "start": "10:00", "end": "11:00", "length": "30", "weeks": "1", "location": "Room 2"}, OH)
    assert q("SELECT COUNT(*) AS n FROM office_slots WHERE location = 'Room 2'")["n"] == 4, "overlaps are skipped"
    d.post(f"{OH}/slots", {"day": day, "start": "11:00", "end": "10:00", "length": "30", "weeks": "1"}, OH)
    assert "end time must be after" in text(d.get(OH))
    # Students can't publish slots.
    assert users["achieng"].post(f"{OH}/slots", {"day": day, "start": "10:00", "end": "11:00", "length": "30"}, OH).status_code == 403

    b = booking_of("achieng@students.test")
    d.post(f"{OH}/slots/{b['slot_id']}/cancel", {}, OH)
    assert q("SELECT status FROM bookings WHERE id = ?", b["id"])["status"] == "booked", "a reason is needed when someone is booked"
    # Another tutor can't cancel David's slot.
    assert users["wanjiru"].post(f"{OH}/slots/{b['slot_id']}/cancel", {"reason": "x"}, OH).status_code == 403
    d.post(f"{OH}/slots/{b['slot_id']}/cancel", {"reason": "I’m off sick, please book Thursday"}, OH)
    assert q("SELECT status FROM bookings WHERE id = ?", b["id"])["status"] == "cancelled"
    n = q("SELECT body FROM notifications WHERE user_id = ? AND dedupe_key LIKE 'oh-cancel:%' ORDER BY id DESC",
          user_id("achieng@students.test"))
    assert "off sick" in n["body"]


def test_unmarked_past_booking_becomes_a_follow_up_and_no_show_is_recorded(app, users):
    """Faith's seeded past booking was never marked, so David has a follow-up. Only David can mark it; a no-show closes
    the follow-up, sends Faith a note and shows on her record and timeline. Future bookings can't be marked yet.
    """
    faith = user_id("faith@students.test")
    b = booking_of("faith@students.test")
    f = q("SELECT * FROM followups WHERE rule_key = ?", f"oh-mark:{b['id']}")
    assert f and f["status"] == "open" and f["owner_id"] == user_id("david@luxdevhq.test")
    assert "Mark" in text(users["david"].get("/queue"))
    assert users["wanjiru"].post(f"{OH}/bookings/{b['id']}/mark", {"status": "no_show"}, OH).status_code == 403
    users["david"].post(f"{OH}/bookings/{b['id']}/mark", {"status": "no_show"}, OH)
    assert q("SELECT status FROM bookings WHERE id = ?", b["id"])["status"] == "no_show"
    assert q("SELECT status FROM followups WHERE id = ?", f["id"])["status"] == "done"
    assert q("SELECT 1 FROM notifications WHERE user_id = ? AND title = 'We missed you at office hours'", faith)
    # Upcoming bookings can't be marked yet.
    daniel = booking_of("daniel@students.test")
    users["david"].post(f"{OH}/bookings/{daniel['id']}/mark", {"status": "attended"}, OH)
    assert q("SELECT status FROM bookings WHERE id = ?", daniel["id"])["status"] == "booked"
    # It shows on the student record and the timeline.
    assert "didn’t come" in text(users["david"].get(f"/students/{faith}"))
    assert "Didn’t come to office hours" in text(users["david"].get(f"/students/{faith}/timeline?show=office"))


def test_reminder_two_hours_before_and_calendar_file(app, users):
    """Running the rules at different times before Daniel's booking: no reminder 3 hours before, exactly one inside the
    2-hour window. The .ics file opens for Daniel and his tutor, not for other students.
    """
    daniel = booking_of("daniel@students.test")
    start = parse(q("SELECT starts_at FROM office_slots WHERE id = ?", daniel["slot_id"])["starts_at"])
    run_rules(at=start - 3 * HOUR)
    assert not q("SELECT 1 FROM notifications WHERE dedupe_key = ?", f"oh-remind:{daniel['id']}")
    run_rules(at=start - 1 * HOUR)
    # A second run inside the window must not send another reminder.
    run_rules(at=start - HOUR / 2)
    assert q("SELECT COUNT(*) AS n FROM notifications WHERE dedupe_key = ?", f"oh-remind:{daniel['id']}")["n"] == 1

    dc = Client(app)
    dc.login("daniel@students.test")
    r = dc.get(f"{OH}/bookings/{daniel['id']}.ics")
    body = text(r)
    assert r.mimetype == "text/calendar" and "BEGIN:VEVENT" in body and "DTSTART:" in body and "meet.google.com" in body
    assert users["achieng"].get(f"{OH}/bookings/{daniel['id']}.ics").status_code == 404
    assert users["david"].get(f"{OH}/bookings/{daniel['id']}.ics").status_code == 200


def test_students_can_get_office_hours_in_the_portal_only(app, users):
    """Office hours notices are optional emails: a student who unticks everything doesn't get them by email."""
    users["grace"].post("/account/notifications", {}, "/account")  # nothing ticked → portal only for optional notices
    grace = q("SELECT * FROM users WHERE email = 'grace@students.test'")
    from luxbound.prefs import wants_email
    assert not wants_email(grace["id"], "office_hours")


# ── Trends ──────────────────────────────────────────────────────────────────────────────
def test_trends_page_and_csv(app, users):
    """The lead's Trends page has charts and number tables; the 4-week CSV has a header and four rows; students get 403;
    a tutor who tries the lead's tutor filter still only sees their own students.
    """
    page = text(users["lead"].get("/trends"))
    assert "<svg" in page and "Live class attendance" in page and "Tickets answered within 1 working day" in page
    assert "Show the numbers" in page
    csv_ = text(users["lead"].get("/trends.csv?weeks=4"))
    lines = csv_.strip().splitlines()
    assert lines[0].lstrip("\ufeff").startswith("Week starting") and len(lines) == 5
    assert users["achieng"].get("/trends").status_code == 403
    # Tutors only see their own students, even if they try the lead’s filter.
    assert "your 4 students" in text(users["david"].get("/trends?tutor=" + str(user_id("wanjiru@luxdevhq.test"))))


def test_trend_numbers_match_the_seeded_classes_and_tickets(app):
    """`trends.compute` over every student matches the seed: weekly attendance rates, at least six tickets, a slow reply
    counted as outside one working day, eight weeks ending with "This week", and attended office hours.
    """
    ids = [r["id"] for r in __import__("luxbound.db", fromlist=["all_"]).all_("SELECT id FROM users WHERE role = 'student'")]
    d = trends.compute(ids, 8, utcnow())
    rates = [a["rate"] for a in d["attendance"] if a["rate"] is not None]
    # W08 everyone, W09 Ian excused, W10 Mercy absent (Kevin late counts), W11 Mercy and Samuel absent.
    assert rates == [100, 100, 88, 75]
    assert sum(t["raised"] for t in d["tickets"]) >= 6
    slow = [t for t in d["tickets"] if t["missed"]]
    assert slow, "the seeded 52-hour reply shows up as outside one working day"
    assert len(d["weeks"]) == 8 and d["weeks"][-1]["label"] == "This week"
    assert sum(o["attended"] for o in d["office"]) >= 3
