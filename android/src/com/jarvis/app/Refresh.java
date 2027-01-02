package com.jarvis.app;

import android.app.job.JobParameters;
import android.app.job.JobService;

/** Runs every so often with the app closed, to pick up reminders made on the laptop. */
public class Refresh extends JobService {
    @Override
    public boolean onStartJob(final JobParameters params) {
        new Thread(() -> {
            Reminders.sync(this);
            jobFinished(params, false);
        }).start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        return false;
    }
}
