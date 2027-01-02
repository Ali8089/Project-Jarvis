package com.jarvis.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.text.InputType;
import android.util.Base64;
import android.view.Gravity;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.io.OutputStream;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Jarvis on the phone: the laptop's own app, shown full screen, paired once with the link from the laptop. */
public class MainActivity extends Activity {
    private static final String MICROPHONE = android.Manifest.permission.RECORD_AUDIO;
    private WebView web;
    private String shown = "";  // the link of the page on screen: the laptop's or the cloud's
    private PermissionRequest waiting;  // the page's ask for the microphone, while the owner is being asked

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(Color.BLACK);
        getWindow().setNavigationBarColor(Color.BLACK);
        String link = saved();
        if (link.isEmpty()) setup(null); else choose();
        shared(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        shared(intent);
    }

    private String saved() {
        return getSharedPreferences("jarvis", MODE_PRIVATE).getString("link", "");
    }

    private String cloud() {
        return getSharedPreferences("jarvis", MODE_PRIVATE).getString("cloud", "");
    }

    /** The laptop when it answers, otherwise the cloud. */
    private void choose() {
        final String link = saved(), cloud = cloud();
        if (cloud.isEmpty() || cloud.equals(link)) {
            open(link);
            return;
        }
        LinearLayout box = column();
        box.addView(text("J.A.R.V.I.S", 30, Color.WHITE));
        box.addView(text("Looking for your laptop\u2026", 15, Color.LTGRAY));
        setContentView(box);
        new Thread(() -> {
            final boolean on = answers(link);
            runOnUiThread(() -> {
                if (!isDestroyed()) open(on ? link : cloud);
            });
        }).start();
    }

    private static boolean answers(String link) {
        try {
            java.net.HttpURLConnection http = (java.net.HttpURLConnection)
                    new java.net.URL("https://" + Uri.parse(link).getHost() + "/manifest.webmanifest").openConnection();
            http.setConnectTimeout(6000);
            http.setReadTimeout(6000);
            boolean there = http.getResponseCode() == 200;
            http.disconnect();
            return there;
        } catch (java.io.IOException e) {
            return false;  // off, asleep or out of reach
        }
    }

    /** From the cloud's page back to the laptop's, which has the voice and the screen, once the laptop answers. */
    private void back(final boolean asked) {
        if (web == null || shown.isEmpty() || shown.equals(saved())) return;
        new Thread(() -> {
            final boolean on = answers(saved());
            runOnUiThread(() -> {
                if (isDestroyed() || shown.equals(saved())) return;
                if (on && asked) open(saved());
                else if (on) web.evaluateJavascript("document.getElementById('task').value", typed -> {
                    if ("\"\"".equals(typed) && !isDestroyed() && !shown.equals(saved())) open(saved());  // never lose what is being typed
                });
                else if (asked) Toast.makeText(this, "The laptop does not answer. Is it awake, with Jarvis on?", Toast.LENGTH_LONG).show();
            });
        }).start();
    }

    /** The pairing link inside a piece of text, or null. Only the laptop's own Tailscale address is accepted. */
    private static String pairing(CharSequence text) {
        if (text == null) return null;
        Matcher m = Pattern.compile("https://[A-Za-z0-9.-]+\\.ts\\.net/?#k=[A-Za-z0-9_-]{30,}").matcher(text);
        return m.find() ? m.group() : null;
    }

    private void shared(Intent intent) {
        if (intent == null || !Intent.ACTION_SEND.equals(intent.getAction())) return;
        final String link = pairing(intent.getCharSequenceExtra(Intent.EXTRA_TEXT));
        intent.setAction(Intent.ACTION_MAIN);
        if (link == null) {
            Toast.makeText(this, "That is not a Jarvis pairing link", Toast.LENGTH_LONG).show();
            return;
        }
        // another app can share any link: the owner says which laptop
        new AlertDialog.Builder(this).setTitle("Pair with this laptop?").setMessage(Uri.parse(link).getHost())
                .setPositiveButton("Pair", (d, w) -> pair(link)).setNegativeButton("Cancel", null).show();
    }

    private void pair(String link) {
        getSharedPreferences("jarvis", MODE_PRIVATE).edit().putString("link", link).apply();
        open(link);
    }

    private void setup(String problem) {
        LinearLayout box = column();
        box.addView(text("J.A.R.V.I.S", 30, Color.WHITE));
        box.addView(text(problem != null ? problem
                : "On the laptop: Settings, Phone, On. Scan the code with your camera, then share the link to Jarvis, "
                + "or copy it and paste it here.", 15, Color.LTGRAY));
        final EditText field = new EditText(this);
        field.setHint("Pairing link");
        field.setTextColor(Color.WHITE);
        field.setHintTextColor(Color.GRAY);
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        box.addView(field);
        box.addView(button("PAIR", () -> {
            String link = pairing(field.getText().toString().trim());
            if (link == null) Toast.makeText(this, "That is not a Jarvis pairing link", Toast.LENGTH_LONG).show();
            else pair(link);
        }));
        if (!saved().isEmpty()) box.addView(button("TRY AGAIN", this::choose));
        setContentView(box);
    }

    private void open(final String link) {
        // reminders ring from the phone itself, so it must be allowed to show them
        if (android.os.Build.VERSION.SDK_INT >= 33
                && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED)
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 2);
        Reminders.watch(this);
        Live.start(this);
        refresh();
        if (web != null) web.destroy();
        shown = link;
        final String laptop = Uri.parse(link).getHost();
        web = new WebView(this);
        web.setBackgroundColor(Color.BLACK);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setDomStorageEnabled(true);
        web.getSettings().setMediaPlaybackRequiresUserGesture(false);  // replies are spoken when they arrive
        web.setWebChromeClient(new WebChromeClient() {  // also shows the page's own question boxes
            @Override
            public void onPermissionRequest(PermissionRequest r) {
                // the microphone only, and only for the laptop's page
                if (!laptop.equals(r.getOrigin().getHost())
                        || !java.util.Arrays.asList(r.getResources()).contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) {
                    r.deny();
                } else if (checkSelfPermission(MICROPHONE) == PackageManager.PERMISSION_GRANTED) {
                    r.grant(new String[]{PermissionRequest.RESOURCE_AUDIO_CAPTURE});
                } else {
                    waiting = r;
                    requestPermissions(new String[]{MICROPHONE}, 1);
                }
            }
        });
        web.addJavascriptInterface(new Bridge(), "JarvisApp");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                return !laptop.equals(r.getUrl().getHost());  // nothing but the laptop is ever shown here
            }

            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame())
                    setup("Can't reach your laptop. Is it awake, with Jarvis on, and Tailscale on here and there?");
            }
        });
        setContentView(web);
        web.loadUrl(link);
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] names, int[] results) {
        if (code != 1 || waiting == null) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED)
            waiting.grant(new String[]{PermissionRequest.RESOURCE_AUDIO_CAPTURE});
        else waiting.deny();
        waiting = null;
    }

    private void refresh() {
        new Thread(() -> Reminders.sync(this)).start();
    }

    @Override
    protected void onResume() {
        super.onResume();
        refresh();
        back(false);
    }

    @Override
    protected void onPause() {
        super.onPause();
        refresh();  // a reminder asked for just before leaving
    }

    private class Bridge {
        /** The page says something finished: it may have set or cancelled a reminder. */
        @JavascriptInterface
        public void sync() {
            refresh();
        }

        /** The cloud's page: the owner wants the laptop's. */
        @JavascriptInterface
        public void laptop() {
            runOnUiThread(() -> back(true));
        }

        /** The laptop's page says where the cloud is. */
        @JavascriptInterface
        public void cloud(String link) {
            if (pairing(link) != null && !pairing(link).equals(saved()))
                getSharedPreferences("jarvis", MODE_PRIVATE).edit().putString("cloud", pairing(link)).apply();
        }

        /** A finished file from the laptop, saved to Downloads. */
        @JavascriptInterface
        public void save(String name, String base64) {
            String said = "Saved to Downloads";
            try {
                ContentValues v = new ContentValues();
                v.put(MediaStore.Downloads.DISPLAY_NAME, name.replaceAll("[\\\\/:*?\"<>|]", "_"));
                v.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS);
                Uri at = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
                try (OutputStream out = getContentResolver().openOutputStream(at)) {
                    out.write(Base64.decode(base64, Base64.DEFAULT));
                }
            } catch (Exception e) {
                said = "Could not save the file";
            }
            final String message = said;
            runOnUiThread(() -> Toast.makeText(MainActivity.this, message, Toast.LENGTH_SHORT).show());
        }
    }

    private LinearLayout column() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER);
        box.setBackgroundColor(Color.BLACK);
        int pad = Math.round(28 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad, pad, pad);
        return box;
    }

    private TextView text(String s, int size, int colour) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(size);
        t.setTextColor(colour);
        t.setGravity(Gravity.CENTER);
        t.setPadding(0, 0, 0, size * 2);
        return t;
    }

    private Button button(String s, Runnable action) {
        Button b = new Button(this);
        b.setText(s);
        b.setOnClickListener(v -> action.run());
        return b;
    }
}
