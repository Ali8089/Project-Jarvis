package com.jarvis.app;

import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.media.AudioAttributes;
import android.media.RingtoneManager;
import android.net.Uri;
import android.os.Build;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.TimeZone;
import java.util.regex.Pattern;

/**
 * The phone's own copy of the laptop's reminders, each with an Android alarm, so they ring with the app closed
 * and the laptop off. The copy is refreshed whenever the app is used and about every 15 minutes in between.
 */
final class Reminders {
    private static final Pattern ALARM = Pattern.compile("\\b(alarm|wake)\\b", Pattern.CASE_INSENSITIVE);
    private static final int JOB = 1;

    private Reminders() {
    }

    private static SharedPreferences store(Context c) {
        return c.getSharedPreferences("jarvis", Context.MODE_PRIVATE);
    }

    private static final String CLOUD = "cloud-";  // before the id of a reminder that came from the cloud

    /** Asks the laptop, and the cloud if there is one, for reminders and questions. Of the one that cannot be
     *  reached, the alarms already set stay as they are. */
    static void sync(final Context context) {
        final Context c = context.getApplicationContext();
        fetch(c, "link", "", "", 0);
        fetch(c, "cloud", CLOUD, "", 0);
    }

    /** One look at the laptop ("link") or the "cloud", held open there up to `wait` seconds until something changes.
     *  Returns the mark of what it has now, or null when it did not answer. */
    static String look(Context c, String from, String have, int wait) {
        return fetch(c, from, "link".equals(from) ? "" : CLOUD, have, wait);
    }

    static boolean knows(Context c, String from) {
        return !store(c).getString(from, "").isEmpty();
    }

    private static String fetch(Context c, String from, String mark, String have, int wait) {
        final Uri link = Uri.parse(store(c).getString(from, ""));
        final String key = link.getFragment() == null ? "" : link.getFragment().replaceFirst("^k=", "");
        if (link.getHost() == null || key.isEmpty()) return null;
        try {
            HttpURLConnection http = (HttpURLConnection) new URL("https://" + link.getHost() + "/api/reminders?wait=" + wait
                    + "&have=" + Uri.encode(have)).openConnection();
            http.setRequestProperty("X-Jarvis", key);
            http.setConnectTimeout(10000);
            http.setReadTimeout(10000 + wait * 1000);
            try {
                if (http.getResponseCode() != 200) return null;
                ByteArrayOutputStream all = new ByteArrayOutputStream();
                try (InputStream in = http.getInputStream()) {
                    byte[] part = new byte[4096];
                    for (int n; (n = in.read(part)) > 0; ) all.write(part, 0, n);
                }
                part(c, read(all.toString("UTF-8")), mark);
                String now = http.getHeaderField("X-Mark");
                return now == null ? "" : now;
            } finally {
                http.disconnect();
            }
        } catch (IOException | JSONException e) {
            android.util.Log.i("Jarvis", "reminders not refreshed: " + e.getClass().getSimpleName());
            return null;
        }
    }

    /** One side's rows replace its old ones; the other side's stay. */
    private static synchronized void part(Context c, List<Due.Row> rows, String mark) {
        List<Due.Row> all = new ArrayList<>();
        for (Due.Row r : saved(c))
            if (r.id.startsWith(CLOUD) == mark.isEmpty()) all.add(r);
        for (Due.Row r : rows) all.add(new Due.Row(mark + r.id, r.text, r.at, r.repeat));
        set(c, all);
    }

    private static List<Due.Row> read(String json) throws JSONException {
        JSONArray rows = new JSONArray(json);
        List<Due.Row> out = new ArrayList<>();
        for (int i = 0; i < rows.length(); i++) {
            JSONObject r = rows.getJSONObject(i);
            out.add(new Due.Row(r.getString("id"), r.getString("text"), r.getLong("at"), r.optString("repeat", "none")));
        }
        return out;
    }

    private static List<Due.Row> saved(Context c) {
        try {
            return read(store(c).getString("reminders", "[]"));
        } catch (JSONException e) {
            return new ArrayList<>();
        }
    }

    private static void save(Context c, List<Due.Row> rows) {
        JSONArray out = new JSONArray();
        try {
            for (Due.Row r : rows)
                out.put(new JSONObject().put("id", r.id).put("text", r.text).put("at", r.at).put("repeat", r.repeat));
        } catch (JSONException e) {
            return;
        }
        store(c).edit().putString("reminders", out.toString()).apply();
    }

    private static synchronized void set(Context c, List<Due.Row> from) {
        long now = System.currentTimeMillis();
        Set<String> rung = store(c).getStringSet("rung", new HashSet<>());
        List<Due.Row> wanted = Due.wanted(from, rung, now, TimeZone.getDefault());
        AlarmManager alarms = c.getSystemService(AlarmManager.class);
        for (String id : Due.gone(saved(c), wanted, now))
            alarms.cancel(ring(c, new Due.Row(id, "", 0, "none")));
        for (Due.Row r : wanted) alarm(c, r);
        save(c, wanted);
    }

    /** After the phone restarts or the app is updated: Android has forgotten the alarms. */
    static synchronized void again(Context c) {
        set(c, saved(c));
        watch(c);
    }

    private static PendingIntent ring(Context c, Due.Row r) {
        Intent i = new Intent(c, Alarm.class).setData(Uri.parse("jarvis://reminder/" + Uri.encode(r.id)))
                .putExtra("id", r.id).putExtra("text", r.text).putExtra("at", r.at).putExtra("repeat", r.repeat);
        return PendingIntent.getBroadcast(c, 0, i, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private static PendingIntent openApp(Context c) {
        return PendingIntent.getActivity(c, 0, new Intent(c, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
    }

    private static void alarm(Context c, Due.Row r) {
        AlarmManager alarms = c.getSystemService(AlarmManager.class);
        if (Build.VERSION.SDK_INT < 31 || alarms.canScheduleExactAlarms())
            alarms.setAlarmClock(new AlarmManager.AlarmClockInfo(r.at, openApp(c)), ring(c, r));  // on time, even asleep
        else
            alarms.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, r.at, ring(c, r));
    }

    /** An alarm went off: show it, and set the next one for a repeating reminder. */
    static synchronized void rang(Context c, Intent i) {
        Due.Row r = new Due.Row(i.getStringExtra("id"), i.getStringExtra("text"), i.getLongExtra("at", 0),
                i.getStringExtra("repeat"));
        Set<String> rung = new LinkedHashSet<>(store(c).getStringSet("rung", new HashSet<>()));
        if (!rung.add(r.once())) return;
        if (rung.size() > 100) {
            rung.clear();
            rung.add(r.once());
        }
        store(c).edit().putStringSet("rung", rung).apply();
        show(c, r);
        List<Due.Row> rows = saved(c);
        rows.removeIf(x -> x.id.equals(r.id));
        if (!"none".equals(r.repeat)) {
            Due.Row then = new Due.Row(r.id, r.text, Due.next(r.at, r.repeat, System.currentTimeMillis(),
                    TimeZone.getDefault()), r.repeat);
            rows.add(then);
            alarm(c, then);
        }
        save(c, rows);
    }

    private static void show(Context c, Due.Row r) {
        boolean loud = ALARM.matcher(r.text).find();  // "wake me", "alarm": rings until dismissed
        NotificationManager manager = c.getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(loud ? "alarms" : "reminders",
                loud ? "Alarms" : "Reminders", NotificationManager.IMPORTANCE_HIGH);
        channel.enableVibration(true);
        if (loud)
            channel.setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM), new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ALARM).setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION).build());
        manager.createNotificationChannel(channel);
        Notification n = new Notification.Builder(c, channel.getId())
                .setSmallIcon(android.R.drawable.ic_popup_reminder)
                .setContentTitle(loud ? "Jarvis alarm" : "Jarvis reminder")
                .setContentText(r.text)
                .setStyle(new Notification.BigTextStyle().bigText(r.text))
                .setCategory(loud ? Notification.CATEGORY_ALARM : Notification.CATEGORY_REMINDER)
                .setContentIntent(openApp(c))
                .setAutoCancel(true)
                .build();
        if (loud) n.flags |= Notification.FLAG_INSISTENT;
        manager.notify(r.id, 0, n);
    }

    /** The refresh in between uses of the app (Android allows no more often than every 15 minutes). */
    static void watch(Context c) {
        JobScheduler jobs = c.getSystemService(JobScheduler.class);
        if (jobs.getPendingJob(JOB) != null) return;
        jobs.schedule(new JobInfo.Builder(JOB, new ComponentName(c, Refresh.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(15 * 60 * 1000)
                .setPersisted(true)
                .build());
    }
}
