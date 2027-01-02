package com.jarvis.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.os.IBinder;

/**
 * Keeps one open line to the laptop and one to the cloud, so an alarm set there, or a question from Jarvis, is on the
 * phone at once and not at the next quarter of an hour. Android asks for a quiet notification while this runs.
 */
public class Live extends Service {
    private static final int WAIT = 100;  // seconds a call is held open at the other end
    private volatile boolean on;

    static void start(Context c) {
        try {
            c.startForegroundService(new Intent(c, Live.class));
        } catch (RuntimeException e) {  // not allowed from the background just now: the quarter-hourly look still runs
            android.util.Log.i("Jarvis", "live line not started: " + e.getClass().getSimpleName());
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int id) {
        try {
            NotificationChannel quiet = new NotificationChannel("live", "Connection to Jarvis", NotificationManager.IMPORTANCE_MIN);
            getSystemService(NotificationManager.class).createNotificationChannel(quiet);
            startForeground(1, new Notification.Builder(this, "live")
                    .setSmallIcon(android.R.drawable.stat_notify_sync_noanim)
                    .setContentTitle("Jarvis is connected")
                    .setContentText("For alarms and questions")
                    .setContentIntent(PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                            PendingIntent.FLAG_IMMUTABLE))
                    .build());
        } catch (RuntimeException e) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!on) {
            on = true;
            line("link");
            line("cloud");
        }
        return START_STICKY;
    }

    private void line(final String from) {
        new Thread(() -> {
            String have = "";
            long pause = 5;
            while (on) {
                String now = Reminders.knows(this, from) ? Reminders.look(this, from, have, WAIT) : null;
                if (now != null) {
                    have = now;
                    pause = 5;
                    if (!now.isEmpty()) continue;  // (empty: an older Jarvis, which does not hold the call)
                    pause = 300;
                }
                try {
                    Thread.sleep(pause * 1000);
                } catch (InterruptedException e) {
                    return;
                }
                pause = Math.min(pause * 2, 300);
            }
        }, "jarvis-" + from).start();
    }

    @Override
    public void onDestroy() {
        on = false;
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
