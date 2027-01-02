package com.jarvis.app;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Calendar;
import java.util.GregorianCalendar;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.TimeZone;

/** The phone's reminder timing, checked on the laptop. android/build.py runs this before it builds. */
public class DueTest {
    private static final TimeZone ZONE = TimeZone.getTimeZone("Europe/London");
    private static int failed;

    private static long at(int month, int day, int hour, int minute) {
        Calendar c = new GregorianCalendar(ZONE);
        c.clear();
        c.set(2026, month - 1, day, hour, minute);
        return c.getTimeInMillis();
    }

    private static void check(String name, boolean ok) {
        if (!ok) {
            failed++;
            System.out.println("  FAIL " + name);
        }
    }

    private static Due.Row row(String id, long at, String repeat) {
        return new Due.Row(id, id, at, repeat);
    }

    private static List<Due.Row> wanted(Set<String> rung, long now, Due.Row... rows) {
        return Due.wanted(Arrays.asList(rows), rung, now, ZONE);
    }

    public static void main(String[] args) {
        long now = at(12, 31, 9, 0);  // a Thursday
        Set<String> none = new HashSet<>();
        check("daily is the same time tomorrow, over a year end",
                Due.next(at(12, 31, 9, 0), "daily", now, ZONE) == at(13, 1, 9, 0));
        check("weekly is seven days on", Due.next(at(12, 31, 9, 0), "weekly", now, ZONE) == at(12, 38, 9, 0));
        check("weekdays skips the weekend (Friday rings, then Monday)",
                Due.next(at(13, 1, 9, 0), "weekdays", at(13, 1, 9, 0), ZONE) == at(13, 4, 9, 0));
        check("a clock change keeps the clock time", Due.next(at(3, 28, 7, 0), "daily", at(3, 28, 7, 0), ZONE) == at(3, 29, 7, 0));
        check("days missed while off are not replayed", Due.next(at(12, 1, 8, 0), "daily", now, ZONE) == at(13, 1, 8, 0));

        check("a future reminder gets an alarm", wanted(none, now, row("a", at(12, 31, 10, 0), "none")).size() == 1);
        check("one due a moment ago and never rung still rings",
                wanted(none, now, row("a", at(12, 31, 8, 59), "none")).size() == 1);
        check("one that has rung is not set again",
                wanted(new HashSet<>(Arrays.asList(row("a", at(12, 31, 8, 59), "none").once())), now,
                        row("a", at(12, 31, 8, 59), "none")).isEmpty());
        check("a long past one is dropped", wanted(none, now, row("a", at(12, 30, 9, 0), "none")).isEmpty());
        check("a past daily one moves on",
                wanted(none, now, row("a", at(12, 30, 8, 0), "daily")).get(0).at == at(13, 1, 8, 0));

        List<Due.Row> had = Arrays.asList(row("kept", at(12, 31, 12, 0), "none"), row("cancelled", at(12, 31, 13, 0), "none"),
                row("ringing", at(12, 31, 9, 0), "none"));
        List<String> gone = Due.gone(had, new ArrayList<>(had.subList(0, 1)), now);
        check("only the cancelled one loses its alarm, not the one due this moment", gone.equals(Arrays.asList("cancelled")));

        System.out.println("DUE: " + (failed == 0 ? "all passed" : failed + " failed"));
        if (failed > 0) System.exit(1);
    }
}
