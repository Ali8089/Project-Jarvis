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
    private PermissionRequest waiting;  // the page's ask for the microphone, while the owner is being asked

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setStatusBarColor(Color.BLACK);
        getWindow().setNavigationBarColor(Color.BLACK);
        String link = saved();
        if (link.isEmpty()) setup(null); else open(link);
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
        if (!saved().isEmpty()) box.addView(button("TRY AGAIN", () -> open(saved())));
        setContentView(box);
    }

    private void open(final String link) {
        if (web != null) web.destroy();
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
        if (waiting == null) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED)
            waiting.grant(new String[]{PermissionRequest.RESOURCE_AUDIO_CAPTURE});
        else waiting.deny();
        waiting = null;
    }

    private class Bridge {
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
