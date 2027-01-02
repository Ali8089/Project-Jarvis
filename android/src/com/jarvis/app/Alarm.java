package com.jarvis.app;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** A reminder's time has come, or the phone has just restarted (or the app was updated). */
public class Alarm extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent.hasExtra("id")) Reminders.rang(context, intent);
        else {
            Reminders.again(context);
            Live.start(context);
        }
    }
}
