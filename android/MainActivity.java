package com.example.nicoia; // Reemplazar por el package real de tu proyecto en Android Studio

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import android.webkit.CookieManager;
import android.webkit.GeolocationPermissions;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.NonNull;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MainActivity extends AppCompatActivity {

    // URL de tu backend desplegado en Render (actualizar si tu subdominio es distinto)
    private static final String APP_URL = "https://nico-ia-backend.onrender.com";
    private static final int PERMISSION_REQUEST_CODE = 1001;

    private WebView webView;
    private ValueCallback<Uri[]> filePathCallback;
    private PermissionRequest pendingWebPermissionRequest;
    private final ExecutorService ioExecutor = Executors.newSingleThreadExecutor();

    private final ActivityResultLauncher<Intent> fileChooserLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (filePathCallback == null) return;

                Uri[] results = null;
                if (result.getResultCode() == Activity.RESULT_OK && result.getData() != null) {
                    Intent data = result.getData();
                    if (data.getClipData() != null) {
                        int count = data.getClipData().getItemCount();
                        results = new Uri[count];
                        for (int i = 0; i < count; i++) {
                            results[i] = data.getClipData().getItemAt(i).getUri();
                        }
                    } else if (data.getData() != null) {
                        results = new Uri[]{data.getData()};
                    }
                }
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            });

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Creamos el WebView programáticamente para no depender de un XML específico
        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#0b0e14"));
        setContentView(webView);

        requestRequiredPermissions();
        configureWebView();
        configureBackNavigation();

        if (savedInstanceState == null) {
            webView.loadUrl(APP_URL);
        } else {
            webView.restoreState(savedInstanceState);
        }
    }

    private void requestRequiredPermissions() {
        List<String> needed = new ArrayList<>();
        String[] basePermissions = new String[]{
                Manifest.permission.CAMERA,
                Manifest.permission.RECORD_AUDIO,
                Manifest.permission.ACCESS_FINE_LOCATION,
                Manifest.permission.ACCESS_COARSE_LOCATION
        };

        for (String perm : basePermissions) {
            if (ContextCompat.checkSelfPermission(this, perm) != PackageManager.PERMISSION_GRANTED) {
                needed.add(perm);
            }
        }

        // En Android 9 o inferior, WRITE_EXTERNAL_STORAGE es necesario para Descargas
        if (Build.VERSION.SDK_INT <= Build.VERSION_CODES.P) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE)
                    != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.WRITE_EXTERNAL_STORAGE);
            }
        }

        if (!needed.isEmpty()) {
            ActivityCompat.requestPermissions(
                    this,
                    needed.toArray(new String[0]),
                    PERMISSION_REQUEST_CODE
            );
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void configureWebView() {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setGeolocationEnabled(true);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);

        // Crítico: permite reproducir automáticamente el audio MP3 de edge-tts sin bloqueo del WebView
        settings.setMediaPlaybackRequiresUserGesture(false);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            settings.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
            CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true);
        }

        // Bridge nativo JavaScript -> Android para guardar PDFs e imágenes en Descargas
        webView.addJavascriptInterface(new AndroidBridge(this), "AndroidBridge");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri == null) return false;
                String host = uri.getHost();
                Uri appUri = Uri.parse(APP_URL);
                if (host != null && appUri.getHost() != null && host.equalsIgnoreCase(appUri.getHost())) {
                    return false; // Mantener navegación interna dentro de la app
                }
                // Enlaces externos se abren en el navegador del teléfono
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (Exception ignored) {
                }
                return true;
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    boolean hasCam = ContextCompat.checkSelfPermission(
                            MainActivity.this, Manifest.permission.CAMERA
                    ) == PackageManager.PERMISSION_GRANTED;
                    boolean hasMic = ContextCompat.checkSelfPermission(
                            MainActivity.this, Manifest.permission.RECORD_AUDIO
                    ) == PackageManager.PERMISSION_GRANTED;

                    if (hasCam && hasMic) {
                        request.grant(request.getResources());
                    } else {
                        pendingWebPermissionRequest = request;
                        ActivityCompat.requestPermissions(
                                MainActivity.this,
                                new String[]{Manifest.permission.CAMERA, Manifest.permission.RECORD_AUDIO},
                                PERMISSION_REQUEST_CODE
                        );
                    }
                });
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(
                    String origin, GeolocationPermissions.Callback callback) {
                callback.invoke(origin, true, false);
            }

            @Override
            public boolean onShowFileChooser(
                    WebView webView,
                    ValueCallback<Uri[]> filePathCallback,
                    FileChooserParams fileChooserParams) {
                if (MainActivity.this.filePathCallback != null) {
                    MainActivity.this.filePathCallback.onReceiveValue(null);
                }
                MainActivity.this.filePathCallback = filePathCallback;

                try {
                    Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                    intent.addCategory(Intent.CATEGORY_OPENABLE);

                    String[] acceptTypes = fileChooserParams != null
                            ? fileChooserParams.getAcceptTypes()
                            : new String[0];
                    String[] resolvedMimes = mapAcceptTypesToMimes(acceptTypes);

                    if (resolvedMimes.length == 1) {
                        intent.setType(resolvedMimes[0]);
                    } else if (resolvedMimes.length > 1) {
                        intent.setType("*/*");
                        intent.putExtra(Intent.EXTRA_MIME_TYPES, resolvedMimes);
                    } else {
                        intent.setType("*/*");
                    }

                    fileChooserLauncher.launch(Intent.createChooser(intent, "Seleccionar archivo"));
                    return true;
                } catch (Exception e) {
                    MainActivity.this.filePathCallback = null;
                    Toast.makeText(MainActivity.this, "No se pudo abrir el selector de archivos.", Toast.LENGTH_SHORT).show();
                    return false;
                }
            }
        });

        // Respaldo para descargas directas HTTPS (GET /api/download-pdf/{token})
        webView.setDownloadListener((url, userAgent, contentDisposition, mimetype, contentLength) -> {
            if (url == null || url.startsWith("blob:") || url.startsWith("data:")) {
                // Las descargas Base64/Blob se manejan vía AndroidBridge.saveBase64File
                return;
            }
            try {
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                String fileName = URLUtil.guessFileName(url, contentDisposition, mimetype);
                if (!fileName.toLowerCase().endsWith(".pdf") && "application/pdf".equalsIgnoreCase(mimetype)) {
                    fileName = "Informe_Nico_IA.pdf";
                }
                req.setMimeType(mimetype);
                req.addRequestHeader("User-Agent", userAgent);
                req.setTitle(fileName);
                req.setDescription("Descargando desde Nico IA...");
                req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName);

                DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                if (dm != null) {
                    dm.enqueue(req);
                    Toast.makeText(MainActivity.this, "Descargando " + fileName + " en Descargas...", Toast.LENGTH_LONG).show();
                }
            } catch (Exception e) {
                Toast.makeText(MainActivity.this, "Error al descargar el archivo.", Toast.LENGTH_SHORT).show();
            }
        });
    }

    private String[] mapAcceptTypesToMimes(String[] acceptTypes) {
        if (acceptTypes == null || acceptTypes.length == 0) {
            return new String[]{"*/*"};
        }
        List<String> mimes = new ArrayList<>();
        for (String raw : acceptTypes) {
            if (raw == null || raw.trim().isEmpty()) continue;
            String item = raw.trim().toLowerCase();
            if (item.contains("/")) {
                mimes.add(item);
            } else if (item.equals(".pdf")) {
                mimes.add("application/pdf");
            } else if (item.equals(".doc")) {
                mimes.add("application/msword");
            } else if (item.equals(".docx")) {
                mimes.add("application/vnd.openxmlformats-officedocument.wordprocessingml.document");
            } else if (item.equals(".txt") || item.equals(".md")) {
                mimes.add("text/plain");
            } else if (item.equals(".csv")) {
                mimes.add("text/csv");
            } else if (item.equals(".json")) {
                mimes.add("application/json");
            }
        }
        if (mimes.isEmpty()) {
            return new String[]{"*/*"};
        }
        return mimes.toArray(new String[0]);
    }

    private void configureBackNavigation() {
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                if (webView != null && webView.canGoBack()) {
                    webView.goBack();
                } else {
                    setEnabled(false);
                    getOnBackPressedDispatcher().onBackPressed();
                }
            }
        });
    }

    @Override
    public void onRequestPermissionsResult(
            int requestCode, @NonNull String[] permissions, @NonNull int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == PERMISSION_REQUEST_CODE && pendingWebPermissionRequest != null) {
            boolean anyGranted = false;
            for (int res : grantResults) {
                if (res == PackageManager.PERMISSION_GRANTED) {
                    anyGranted = true;
                    break;
                }
            }
            if (anyGranted) {
                pendingWebPermissionRequest.grant(pendingWebPermissionRequest.getResources());
            } else {
                pendingWebPermissionRequest.deny();
            }
            pendingWebPermissionRequest = null;
        }
    }

    @Override
    protected void onSaveInstanceState(@NonNull Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) {
            webView.saveState(outState);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (webView != null) webView.onResume();
    }

    @Override
    protected void onPause() {
        if (webView != null) webView.onPause();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        ioExecutor.shutdown();
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }

    // ==========================================================================
    // BRIDGE NATIVO PARA GUARDAR PDFs E IMÁGENES EN LA CARPETA DESCARGAS
    // ==========================================================================
    private class AndroidBridge {
        private final Context context;

        AndroidBridge(Context context) {
            this.context = context;
        }

        @JavascriptInterface
        public void saveBase64File(String base64Data, String rawFileName, String mimeType) {
            if (base64Data == null || base64Data.trim().isEmpty()) {
                runOnUiThread(() -> Toast.makeText(context, "Archivo vacío.", Toast.LENGTH_SHORT).show());
                return;
            }

            final String safeName = sanitizeFileName(rawFileName, mimeType);
            final String safeMime = (mimeType != null && !mimeType.isEmpty()) ? mimeType : "application/pdf";

            ioExecutor.execute(() -> {
                try {
                    String pureBase64 = base64Data.contains(",")
                            ? base64Data.substring(base64Data.indexOf(",") + 1)
                            : base64Data;
                    byte[] bytes = Base64.decode(pureBase64, Base64.DEFAULT);

                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        ContentValues values = new ContentValues();
                        values.put(MediaStore.Downloads.DISPLAY_NAME, safeName);
                        values.put(MediaStore.Downloads.MIME_TYPE, safeMime);
                        values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS);
                        values.put(MediaStore.Downloads.IS_PENDING, 1);

                        ContentResolver resolver = context.getContentResolver();
                        Uri uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
                        if (uri == null) {
                            throw new IllegalStateException("No se pudo crear el archivo en MediaStore.Downloads");
                        }
                        try (OutputStream os = resolver.openOutputStream(uri)) {
                            if (os == null) throw new IllegalStateException("OutputStream nulo");
                            os.write(bytes);
                            os.flush();
                        }
                        values.clear();
                        values.put(MediaStore.Downloads.IS_PENDING, 0);
                        resolver.update(uri, values, null, null);
                    } else {
                        File downloadsDir = Environment.getExternalStoragePublicDirectory(
                                Environment.DIRECTORY_DOWNLOADS
                        );
                        if (!downloadsDir.exists()) {
                            //noinspection ResultOfMethodCallIgnored
                            downloadsDir.mkdirs();
                        }
                        File targetFile = new File(downloadsDir, safeName);
                        try (FileOutputStream fos = new FileOutputStream(targetFile)) {
                            fos.write(bytes);
                            fos.flush();
                        }
                        MediaScannerConnection.scanFile(
                                context,
                                new String[]{targetFile.getAbsolutePath()},
                                new String[]{safeMime},
                                null
                        );
                    }

                    runOnUiThread(() -> Toast.makeText(
                            context,
                            "Guardado en Descargas: " + safeName,
                            Toast.LENGTH_LONG
                    ).show());
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(
                            context,
                            "No se pudo guardar el archivo: " + e.getMessage(),
                            Toast.LENGTH_LONG
                    ).show());
                }
            });
        }

        private String sanitizeFileName(String raw, String mimeType) {
            String name = (raw == null || raw.trim().isEmpty())
                    ? "Informe_Nico_IA_" + System.currentTimeMillis()
                    : raw.trim();
            name = name.replaceAll("[^a-zA-Z0-9._-]", "_");
            if (!name.contains(".")) {
                if ("image/jpeg".equalsIgnoreCase(mimeType)) name += ".jpg";
                else if ("image/png".equalsIgnoreCase(mimeType)) name += ".png";
                else name += ".pdf";
            }
            return name;
        }
    }
}
