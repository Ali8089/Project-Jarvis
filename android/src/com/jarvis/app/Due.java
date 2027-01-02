package com.jarvis.app;

import java.util.ArrayList;
import java.util.Calendar;
import java.util.List;
import java.util.Set;
import java.util.TimeZone;

/** When a reminder rings. No Android in here, so it can be tested on the laptop (android/test/DueTest.java). */
final class Due {
    private static final long LATE = 10 * 60 * 1000;  // this far past and never rung: it is not rung now

    static final class Row {
        final String id, text, repeat;
        final long at;

        Row(String id, String text, long at, String repeat) {
            this.id = id;
            this.text = text;
            this.at = at;
            this.repeat = repeat;
        }

        String once() {  // this one ringing, not the reminder for ever
            return id + "@" + at;
        }
    }

    /** The next time after `now` for a daily, weekdays or weekly reminder, at the same clock time. */
    static long next(long at, String repeat, long now, TimeZone zone) {
        Calendar c = Calendar.getInstance(zone);
        c.setTimeInMillis(at);
        do {
            c.add(Calendar.DAY_OF_MONTH, "weekly".equals(repeat) ? 7 : 1);
        } while (c.getTimeInMillis() <= now || ("weekdays".equals(repeat)
                && (c.get(Calendar.DAY_OF_WEEK) == Calendar.SATURDAY || c.get(Calendar.DAY_OF_WEEK) == Calendar.SUNDAY)));
        return c.getTimeInMillis();
    }

    /** What should have an alarm: a time that has already rung (or is long gone) moves on or is dropped. */
    static List<Row> wanted(List<Row> from, Set<String> rung, long now, TimeZone zone) {
        List<Row> out = new ArrayList<>();
        for (Row r : from) {
            if (r.at > now || (!rung.contains(r.once()) && now - r.at <= LATE)) out.add(r);
            else if (!"none".equals(r.repeat)) out.add(new Row(r.id, r.text, next(r.at, r.repeat, now, zone), r.repeat));
        }
        return out;
    }

    /** Ids whose alarm must go: cancelled on the laptop. One that is due this moment is left to ring. */
    static List<String> gone(List<Row> had, List<Row> wanted, long now) {
        List<String> out = new ArrayList<>();
        for (Row old : had) {
            boolean still = false;
            for (Row r : wanted) still |= r.id.equals(old.id);
            if (!still && old.at > now) out.add(old.id);
        }
        return out;
    }
}
