package com.ambar.agent;

import android.accounts.Account;
import android.accounts.AccountManager;
import android.app.Activity;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.PermissionInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.drawable.Drawable;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.net.Uri;
import android.net.wifi.ScanResult;
import android.net.wifi.WifiConfiguration;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.telephony.SubscriptionInfo;
import android.telephony.SubscriptionManager;
import android.telephony.TelephonyManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.StatFs;
import android.provider.Settings;
import android.util.Base64;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.Charset;
import java.util.ArrayDeque;
import java.util.HashSet;
import java.util.LinkedHashSet;

/**
 * Ambar Agent.
 *
 * Bilgisayar "adb forward tcp:N localabstract:ambar_agent" ile bu sokete bağlanır.
 * İlk satır oturum anahtarıdır (am start --es anahtar ... ile verilir); eşleşmezse bağlantı kapatılır.
 * Sonra her satır bir komuttur; yanıt çerçeveler halinde gelir: [4 bayt uzunluk (big endian)][veri], uzunluk 0 = bitti.
 *
 *   bilgi                 cihaz ve izin bilgisi (tek JSON)
 *   sorgu <uri>           içerik sağlayıcısının tüm satırları (satır başına bir JSON çerçevesi; BLOB -> base64)
 *   akis <uri>            içerik akışı (MMS eki, kişi fotoğrafı) ham baytlar
 *   uygulamalar           yüklü paketler (ad, sürüm, kurulum zamanları, izinler, simge PNG base64)
 *   hesaplar              AccountManager hesapları
 *   bluetooth             eşleşmiş Bluetooth cihazları
 *   wifi                  Wi-Fi erişim noktaları: kayıtlı ağlar, bağlı ağ, görünen ağlar
 *   sim                   SIM abonelikleri: numara, operatör, ICCID/IMSI (Android'in izin verdiği kadarıyla,
 *                         dumpsys çıktısındaki maskeleme olmadan)
 *   izin_iste             eksik izinleri telefonda kullanıcıya sordurur (adb 'pm grant' yapamayan ROM'lar)
 *   dosya_izni durum      "tüm dosyalara erişim" izni var mı
 *   dosya_izni iste       telefonda izin ekranını açar (kullanıcı onayı); izin verilince liste/dosya çalışır
 *   kokler                depolama kökleri (dahili bellek, takılı SD kart) ve boyutları
 *   liste <kök>           kökün altındaki tüm dosya ve klasörler (satır başına bir JSON çerçevesi)
 *   dosya <yol>           dosyanın içeriği: ilk çerçeve JSON başlık {"b":boyut,"t":zaman}, sonrası ham baytlar
 *   bitir                 bağlantıyı kapatır ve uygulamayı kapatır
 *
 * Uygulama yalnızca OKUR; telefondaki hiçbir veriyi değiştirmez. İnternet izni yoktur.
 */
public class Ana extends Activity {
    static final String SOKET = "ambar_agent";
    static final Charset UTF8 = Charset.forName("UTF-8");

    volatile String anahtar;
    volatile LocalServerSocket sunucu;
    TextView durumYazi, baytYazi;
    Nabiz nabiz;
    volatile String durum = "Bilgisayar bağlantısı bekleniyor...";
    volatile long gonderilen = 0;

    static final int TURUNCU = 0xFFF59E0B, LACIVERT = 0xFF0D2340, SOLUK = 0xFF6B7280, ARKA = 0xFFFFFFFF;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        setContentView(ekran());
        anahtar = getIntent().getStringExtra("anahtar");
        guncelle();
        izinleriSor();                       // eksik izinler varsa kullanıcıya sorulur
        new Thread(new Runnable() { public void run() { sun(); } }, "ambar-sunucu").start();
    }

    @Override
    protected void onNewIntent(android.content.Intent i) {
        super.onNewIntent(i);
        String a = i.getStringExtra("anahtar");
        if (a != null) anahtar = a;
    }

    void guncelle() {
        runOnUiThread(new Runnable() {
            public void run() {
                if (durumYazi == null) return;
                durumYazi.setText(durum);
                baytYazi.setText(boyut(gonderilen) + " aktarıldı");
            }
        });
    }

    static String boyut(long b) {
        if (b < 1024) return b + " B";
        if (b < 1024 * 1024) return String.format("%.1f KB", b / 1024.0);
        if (b < 1024L * 1024 * 1024) return String.format("%.1f MB", b / (1024.0 * 1024));
        return String.format("%.2f GB", b / (1024.0 * 1024 * 1024));
    }

    int dp(float v) {
        return (int) (v * getResources().getDisplayMetrics().density + 0.5f);
    }

    TextView metin(String s, float boyut, int renk, boolean kalin) {
        TextView t = new TextView(this);
        t.setText(s);
        t.setTextSize(boyut);
        t.setTextColor(renk);
        t.setGravity(Gravity.CENTER);
        if (kalin) t.setTypeface(Typeface.DEFAULT_BOLD);
        return t;
    }

    /** Ekranı kodla kurar (APK'da kaynak dosyası yok): başlık, canlı nabız, durum ve aktarım sayacı. */
    View ekran() {
        LinearLayout kok = new LinearLayout(this);
        kok.setOrientation(LinearLayout.VERTICAL);
        kok.setGravity(Gravity.CENTER);
        kok.setBackgroundColor(ARKA);
        kok.setPadding(dp(28), dp(36), dp(28), dp(36));

        kok.addView(metin("Ambar Agent", 26, LACIVERT, true));
        TextView alt = metin("Android Veri Alma Aracı", 14, SOLUK, false);
        alt.setPadding(0, dp(4), 0, dp(24));
        kok.addView(alt);

        nabiz = new Nabiz(this);
        kok.addView(nabiz, new LinearLayout.LayoutParams(dp(170), dp(170)));

        durumYazi = metin(durum, 16, LACIVERT, true);
        durumYazi.setPadding(0, dp(26), 0, dp(6));
        kok.addView(durumYazi);

        baytYazi = metin(boyut(0) + " aktarıldı", 14, TURUNCU, true);
        kok.addView(baytYazi);

        TextView not = metin("Veriler USB kablosu üzerinden bilgisayara aktarılıyor.\n"
                + "Telefondaki hiçbir veri değiştirilmez.\n"
                + "İşlem bitene kadar ekranı açık tutun ve kabloyu çıkarmayın.", 13, SOLUK, false);
        not.setPadding(0, dp(28), 0, 0);
        not.setLineSpacing(dp(4), 1f);
        kok.addView(not);
        return kok;
    }

    /** Aktarımı gösteren canlı çizim: dışa açılan halkalar ve dönen yay. */
    class Nabiz extends View {
        final Paint boya = new Paint(Paint.ANTI_ALIAS_FLAG);
        final RectF cerceve = new RectF();
        final Path ok = new Path();
        final long baslangic = System.currentTimeMillis();

        Nabiz(android.content.Context c) {
            super(c);
        }

        @Override
        protected void onDraw(Canvas c) {
            float gecen = (System.currentTimeMillis() - baslangic) / 1000f;
            float cx = getWidth() / 2f, cy = getHeight() / 2f, r = Math.min(cx, cy);

            for (int i = 0; i < 3; i++) {                       // dışa açılan halkalar
                float f = ((gecen / 1.8f) + i / 3f) % 1f;
                boya.setStyle(Paint.Style.STROKE);
                boya.setStrokeWidth(r * 0.05f);
                boya.setColor(TURUNCU);
                boya.setAlpha((int) (170 * (1 - f)));
                c.drawCircle(cx, cy, r * (0.42f + 0.55f * f), boya);
            }

            boya.setAlpha(255);                                 // dönen yay
            boya.setColor(TURUNCU);
            boya.setStrokeWidth(r * 0.08f);
            boya.setStrokeCap(Paint.Cap.ROUND);
            cerceve.set(cx - r * 0.40f, cy - r * 0.40f, cx + r * 0.40f, cy + r * 0.40f);
            c.drawArc(cerceve, (gecen * 160f) % 360f, 110, false, boya);

            boya.setStyle(Paint.Style.FILL);                    // ortadaki daire
            boya.setColor(LACIVERT);
            c.drawCircle(cx, cy, r * 0.30f, boya);

            float a = r * 0.15f;                                // içeri aktarım oku
            float kayma = (float) Math.sin(gecen * 3.2f) * r * 0.035f;
            ok.reset();
            ok.moveTo(cx - a, cy + kayma - a * 0.25f);
            ok.lineTo(cx + a, cy + kayma - a * 0.25f);
            ok.lineTo(cx, cy + kayma + a * 0.75f);
            ok.close();
            boya.setColor(Color.WHITE);
            c.drawPath(ok, boya);
            boya.setStyle(Paint.Style.STROKE);
            boya.setStrokeWidth(r * 0.055f);
            c.drawLine(cx, cy + kayma - a * 0.95f, cx, cy + kayma - a * 0.3f, boya);

            postInvalidateOnAnimation();
        }
    }

    @Override
    protected void onDestroy() {
        try { if (sunucu != null) sunucu.close(); } catch (IOException ignored) { }
        super.onDestroy();
    }

    // ------------------------------------------------------------------ sunucu
    void sun() {
        try {
            sunucu = new LocalServerSocket(SOKET);
        } catch (IOException e) {
            durum = "Soket açılamadı: " + e;
            guncelle();
            return;
        }
        while (true) {
            LocalSocket s;
            try {
                s = sunucu.accept();
            } catch (IOException e) {
                return;     // sunucu kapatıldı
            }
            try {
                if (oturum(s)) break;
            } catch (Exception e) {
                durum = "Bağlantı kesildi: " + e.getMessage();
                guncelle();
            } finally {
                try { s.close(); } catch (IOException ignored) { }
            }
        }
        try { sunucu.close(); } catch (IOException ignored) { }
        runOnUiThread(new Runnable() { public void run() { finish(); } });
    }

    /** true: "bitir" komutu geldi. */
    boolean oturum(LocalSocket s) throws Exception {
        BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), UTF8));
        DataOutputStream out = new DataOutputStream(s.getOutputStream());
        String gelen = in.readLine();
        if (anahtar == null || gelen == null || !anahtar.equals(gelen.trim())) {
            cerceve(out, new JSONObject().put("hata", "Oturum anahtarı geçersiz").toString().getBytes(UTF8));
            out.writeInt(0);
            return false;
        }
        durum = "Bilgisayara bağlandı";
        guncelle();
        String komut;
        while ((komut = in.readLine()) != null) {
            komut = komut.trim();
            int bosluk = komut.indexOf(' ');
            String ad = bosluk < 0 ? komut : komut.substring(0, bosluk);
            String arg = bosluk < 0 ? "" : komut.substring(bosluk + 1);
            try {
                if (ad.equals("bitir")) {
                    out.writeInt(0);
                    out.flush();
                    return true;
                } else if (ad.equals("bilgi")) {
                    cerceve(out, bilgi().toString().getBytes(UTF8));
                } else if (ad.equals("sorgu")) {
                    durum = "Okunuyor: " + arg;
                    guncelle();
                    sorgu(out, Uri.parse(arg));
                } else if (ad.equals("akis")) {
                    akis(out, Uri.parse(arg));
                } else if (ad.equals("uygulamalar")) {
                    durum = "Uygulamalar okunuyor";
                    guncelle();
                    uygulamalar(out);
                } else if (ad.equals("hesaplar")) {
                    hesaplar(out);
                } else if (ad.equals("bluetooth")) {
                    bluetooth(out);
                } else if (ad.equals("wifi")) {
                    wifi(out);
                } else if (ad.equals("sim")) {
                    sim(out);
                } else if (ad.equals("izin_iste")) {
                    izinIste(out);
                } else if (ad.equals("dosya_izni")) {
                    dosyaIzni(out, arg);
                } else if (ad.equals("kokler")) {
                    kokler(out);
                } else if (ad.equals("liste")) {
                    durum = "Dosyalar listeleniyor";
                    guncelle();
                    liste(out, arg);
                } else if (ad.equals("dosya")) {
                    dosya(out, arg);
                } else {
                    hata(out, "Bilinmeyen komut: " + ad);
                }
            } catch (SecurityException e) {
                hata(out, "İzin yok: " + e.getMessage());
            } catch (Exception e) {
                hata(out, e.getClass().getSimpleName() + ": " + e.getMessage());
            }
            out.writeInt(0);
            out.flush();
            guncelle();
        }
        return false;
    }

    void cerceve(DataOutputStream out, byte[] b) throws IOException {
        out.writeInt(b.length);
        out.write(b);
        gonderilen += b.length;
    }

    void hata(DataOutputStream out, String m) throws Exception {
        cerceve(out, new JSONObject().put("_hata", m).toString().getBytes(UTF8));
    }

    // ------------------------------------------------------------------ komutlar
    JSONObject bilgi() throws Exception {
        JSONObject j = new JSONObject();
        j.put("surum", 1);
        j.put("sdk", Build.VERSION.SDK_INT);
        j.put("android", Build.VERSION.RELEASE);
        j.put("marka", Build.MANUFACTURER);
        j.put("model", Build.MODEL);
        j.put("cihaz", Build.DEVICE);
        j.put("yapi", Build.DISPLAY);
        j.put("parmak_izi", Build.FINGERPRINT);
        JSONObject izin = new JSONObject();
        String[] liste = getPackageManager().getPackageInfo(getPackageName(), PackageManager.GET_PERMISSIONS).requestedPermissions;
        if (liste != null) {
            for (String p : liste) {
                izin.put(p, Build.VERSION.SDK_INT < 23 || checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED);
            }
        }
        j.put("izinler", izin);
        return j;
    }

    void sorgu(DataOutputStream out, Uri uri) throws Exception {
        Cursor c = getContentResolver().query(uri, null, null, null, null);
        if (c == null) {
            hata(out, "Sağlayıcı yanıt vermedi: " + uri);
            return;
        }
        try {
            String[] kol = c.getColumnNames();
            while (c.moveToNext()) {
                JSONObject r = new JSONObject();
                for (int i = 0; i < kol.length; i++) {
                    int tur;
                    try { tur = c.getType(i); } catch (Exception e) { tur = Cursor.FIELD_TYPE_STRING; }
                    switch (tur) {
                        case Cursor.FIELD_TYPE_NULL: break;
                        case Cursor.FIELD_TYPE_BLOB:
                            byte[] b = c.getBlob(i);
                            if (b != null && b.length <= 4 * 1024 * 1024) r.put(kol[i], "base64:" + Base64.encodeToString(b, Base64.NO_WRAP));
                            break;
                        default:
                            r.put(kol[i], c.getString(i));
                    }
                }
                cerceve(out, r.toString().getBytes(UTF8));
            }
        } finally {
            c.close();
        }
    }

    void akis(DataOutputStream out, Uri uri) throws Exception {
        InputStream in = getContentResolver().openInputStream(uri);
        if (in == null) {
            hata(out, "Akış açılamadı");
            return;
        }
        try {
            byte[] tampon = new byte[64 * 1024];
            int n;
            while ((n = in.read(tampon)) > 0) {
                out.writeInt(n);
                out.write(tampon, 0, n);
                gonderilen += n;
            }
        } finally {
            in.close();
        }
    }

    void uygulamalar(DataOutputStream out) throws Exception {
        PackageManager pm = getPackageManager();
        for (PackageInfo p : pm.getInstalledPackages(PackageManager.GET_PERMISSIONS)) {
            JSONObject r = new JSONObject();
            ApplicationInfo a = p.applicationInfo;
            r.put("paket", p.packageName);
            r.put("surum_adi", p.versionName);
            r.put("surum", Build.VERSION.SDK_INT >= 28 ? p.getLongVersionCode() : p.versionCode);
            r.put("ilk_yukleme", p.firstInstallTime);
            r.put("guncelleme", p.lastUpdateTime);
            try { r.put("yukleyen", pm.getInstallerPackageName(p.packageName)); } catch (Exception ignored) { }
            if (a != null) {
                r.put("ad", String.valueOf(a.loadLabel(pm)));
                r.put("sistem", (a.flags & ApplicationInfo.FLAG_SYSTEM) != 0);
                r.put("etkin", a.enabled);
                r.put("uid", a.uid);
                r.put("apk", a.sourceDir);
                r.put("veri_klasoru", a.dataDir);
                try { r.put("simge", "base64:" + png(a.loadIcon(pm), 96)); } catch (Exception ignored) { }
            }
            if (p.requestedPermissions != null) {
                JSONArray izin = new JSONArray();
                for (int i = 0; i < p.requestedPermissions.length; i++) {
                    boolean verildi = p.requestedPermissionsFlags != null
                            && (p.requestedPermissionsFlags[i] & PackageInfo.REQUESTED_PERMISSION_GRANTED) != 0;
                    izin.put(p.requestedPermissions[i] + (verildi ? " (verildi)" : ""));
                }
                r.put("izinler", izin);
            }
            cerceve(out, r.toString().getBytes(UTF8));
        }
    }

    static String png(Drawable d, int boyut) {
        Bitmap bmp = Bitmap.createBitmap(boyut, boyut, Bitmap.Config.ARGB_8888);
        Canvas c = new Canvas(bmp);
        d.setBounds(0, 0, boyut, boyut);
        d.draw(c);
        ByteArrayOutputStream o = new ByteArrayOutputStream();
        bmp.compress(Bitmap.CompressFormat.PNG, 100, o);
        return Base64.encodeToString(o.toByteArray(), Base64.NO_WRAP);
    }

    /**
     * SIM abonelikleri. Telefonun dumpsys çıktısı Android 14+ üzerinde numarayı, ICCID ve IMSI'yi maskeler
     * (89...[****]); uygulama izniyle okunduğunda bu alanlar maskesiz gelir. ICCID/IMSI/IMEI Android 10 ve
     * sonrasında yalnızca ayrıcalıklı uygulamalara açıktır: alınamayanlar JSON'a konmaz.
     */
    void sim(DataOutputStream out) throws Exception {
        TelephonyManager tm = (TelephonyManager) getSystemService(TELEPHONY_SERVICE);
        SubscriptionManager sm = Build.VERSION.SDK_INT >= 22
                ? (SubscriptionManager) getSystemService(Context.TELEPHONY_SUBSCRIPTION_SERVICE) : null;
        boolean bulundu = false;
        if (sm != null) {
            java.util.List<SubscriptionInfo> liste = null;
            try {
                liste = sm.getActiveSubscriptionInfoList();
            } catch (Exception e) {
                hata(out, "abonelikler okunamadı: " + e.getMessage());
            }
            for (SubscriptionInfo i : liste == null ? new java.util.ArrayList<SubscriptionInfo>() : liste) {
                JSONObject j = new JSONObject();
                int sid = i.getSubscriptionId();
                j.put("id", sid);
                koy(j, "number", i.getNumber());
                koy(j, "carrierName", i.getCarrierName());
                koy(j, "displayName", i.getDisplayName());
                koy(j, "countryIso", i.getCountryIso());
                j.put("simSlotIndex", i.getSimSlotIndex());
                try { koy(j, "iccId", i.getIccId()); } catch (Exception ignored) { }
                try { j.put("isEmbedded", Build.VERSION.SDK_INT >= 28 && i.isEmbedded()); } catch (Exception ignored) { }
                try { koy(j, "cardString", Build.VERSION.SDK_INT >= 29 ? i.getCardId() + "" : null); } catch (Exception ignored) { }
                if (Build.VERSION.SDK_INT >= 29) {
                    try { koy(j, "mcc", i.getMccString()); koy(j, "mnc", i.getMncString()); } catch (Exception ignored) { }
                } else {
                    koy(j, "mcc", i.getMcc() + "");
                    koy(j, "mnc", i.getMnc() + "");
                }
                telefonAlanlari(j, tm, sid);
                j.put("kaynak", "agent");
                cerceve(out, j.toString().getBytes(UTF8));
                bulundu = true;
            }
        }
        if (!bulundu && tm != null) {                   // tek SIM / eski cihaz
            JSONObject j = new JSONObject();
            j.put("id", SubscriptionManager.getDefaultSubscriptionId());
            telefonAlanlari(j, tm, -1);
            j.put("kaynak", "agent");
            cerceve(out, j.toString().getBytes(UTF8));
        }
    }

    /** TelephonyManager alanları: Android sürümü ve izin elverdiği ölçüde doldurulur. */
    void telefonAlanlari(JSONObject j, TelephonyManager tm, int sid) {
        if (tm == null) return;
        TelephonyManager t = tm;
        try {
            if (sid >= 0 && Build.VERSION.SDK_INT >= 24) t = tm.createForSubscriptionId(sid);
        } catch (Exception ignored) { }
        try { koy(j, "operator", t.getSimOperator()); } catch (Exception ignored) { }
        try { koy(j, "operatorName", t.getSimOperatorName()); } catch (Exception ignored) { }
        try { koy(j, "networkName", t.getNetworkOperatorName()); } catch (Exception ignored) { }
        try { koy(j, "countryIso2", t.getSimCountryIso()); } catch (Exception ignored) { }
        try { j.put("simState", t.getSimState()); } catch (Exception ignored) { }
        try { j.put("phoneType", t.getPhoneType()); } catch (Exception ignored) { }
        try { koy(j, "line1", t.getLine1Number()); } catch (Exception e) { j.remove("line1"); }
        try { koy(j, "iccIdTm", t.getSimSerialNumber()); } catch (Exception ignored) { }   // Android 10+: ayrıcalıklı
        try { koy(j, "imsi", t.getSubscriberId()); } catch (Exception ignored) { }         // Android 10+: ayrıcalıklı
        try { koy(j, "imei", Build.VERSION.SDK_INT >= 26 ? t.getImei() : t.getDeviceId()); } catch (Exception ignored) { }
    }

    static void koy(JSONObject j, String ad, CharSequence v) throws org.json.JSONException {
        if (v != null && v.length() > 0) j.put(ad, v.toString());
    }

    /**
     * Wi-Fi erişim noktaları. Android'in izin verdiği kadarı alınır:
     * kayıtlı ağlar (Android 10 öncesi), o anda bağlı ağ ve çevrede görünen ağlar.
     * Kayıtlı ağların parolaları yalnızca root ile okunabilir; burada yer almaz.
     */
    void wifi(DataOutputStream out) throws Exception {
        WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
        if (wm == null) {
            hata(out, "Wi-Fi servisi yok");
            return;
        }
        try {
            WifiInfo b = wm.getConnectionInfo();
            if (b != null && b.getNetworkId() != -1) {
                JSONObject j = new JSONObject();
                j.put("kaynak", "bagli");
                j.put("ad", b.getSSID() == null ? null : b.getSSID().replaceAll("^\"|\"$", ""));
                j.put("bssid", b.getBSSID());
                j.put("sinyal", b.getRssi());
                j.put("hiz", b.getLinkSpeed());
                j.put("gizli", b.getHiddenSSID());
                j.put("ip", b.getIpAddress());
                cerceve(out, j.toString().getBytes(UTF8));
            }
        } catch (Exception e) {
            hata(out, "bağlı ağ okunamadı: " + e.getMessage());
        }
        try {                                   // Android 10+: yalnızca uygulamanın kendi ağları döner
            java.util.List<WifiConfiguration> kayitli = wm.getConfiguredNetworks();
            if (kayitli != null) {
                for (WifiConfiguration c : kayitli) {
                    JSONObject j = new JSONObject();
                    j.put("kaynak", "kayitli");
                    j.put("ad", c.SSID == null ? null : c.SSID.replaceAll("^\"|\"$", ""));
                    j.put("bssid", c.BSSID);
                    j.put("ag_no", c.networkId);
                    j.put("gizli", c.hiddenSSID);
                    j.put("durum", c.status);
                    cerceve(out, j.toString().getBytes(UTF8));
                }
            }
        } catch (Exception e) {
            hata(out, "kayıtlı ağlar okunamadı (Android 10+ erişime kapatır): " + e.getMessage());
        }
        try {                                   // çevredeki ağlar: konum izni ve konum servisi gerekir
            java.util.List<ScanResult> tarama = wm.getScanResults();
            if (tarama != null) {
                for (ScanResult r : tarama) {
                    JSONObject j = new JSONObject();
                    j.put("kaynak", "cevrede");
                    j.put("ad", r.SSID);
                    j.put("bssid", r.BSSID);
                    j.put("sinyal", r.level);
                    j.put("frekans", r.frequency);
                    j.put("guvenlik", r.capabilities);
                    if (Build.VERSION.SDK_INT >= 17) j.put("gorulme", r.timestamp);
                    cerceve(out, j.toString().getBytes(UTF8));
                }
            }
        } catch (Exception e) {
            hata(out, "çevredeki ağlar okunamadı: " + e.getMessage());
        }
    }

    /** Uygulamanın istediği, kullanıcı onayı gereken (dangerous) ve henüz verilmemiş izinler. */
    String[] eksikIzinler() {
        if (Build.VERSION.SDK_INT < 23) return new String[0];
        java.util.ArrayList<String> eksik = new java.util.ArrayList<String>();
        try {
            PackageManager pm = getPackageManager();
            String[] istenen = pm.getPackageInfo(getPackageName(), PackageManager.GET_PERMISSIONS).requestedPermissions;
            for (String izin : istenen == null ? new String[0] : istenen) {
                if (checkSelfPermission(izin) == PackageManager.PERMISSION_GRANTED) continue;
                try {
                    PermissionInfo bilgi = pm.getPermissionInfo(izin, 0);
                    int seviye = Build.VERSION.SDK_INT >= 28 ? bilgi.getProtection() : (bilgi.protectionLevel & 0xf);
                    if (seviye == PermissionInfo.PROTECTION_DANGEROUS) eksik.add(izin);
                } catch (Exception ignored) { }
            }
        } catch (Exception ignored) { }
        return eksik.toArray(new String[0]);
    }

    /**
     * Eksik izinleri telefonda kullanıcıya sorar.
     *
     * Bazı ROM'larda (Android 15 / HyperOS) adb kabuğunda GRANT_RUNTIME_PERMISSIONS bulunmadığı için
     * ne "adb install -g" ne de "pm grant" çalışır; izinleri yalnızca kullanıcı verebilir.
     */
    void izinleriSor() {
        final String[] eksik = eksikIzinler();
        if (eksik.length == 0) return;
        durum = "Telefonda " + eksik.length + " izin onayı bekleniyor...";
        guncelle();
        runOnUiThread(new Runnable() {
            public void run() {
                try {
                    requestPermissions(eksik, 1);
                } catch (Exception ignored) { }
            }
        });
    }

    @Override
    public void onRequestPermissionsResult(int kod, String[] izinler, int[] sonuc) {
        int verilen = 0;
        for (int r : sonuc) if (r == PackageManager.PERMISSION_GRANTED) verilen++;
        String[] kalan = eksikIzinler();
        durum = kalan.length == 0 ? "İzinler verildi, veri okunabilir"
                : verilen + " izin verildi, " + kalan.length + " izin bekliyor";
        guncelle();
        if (kalan.length > 0 && kalan.length < izinler.length) izinleriSor();   // kalanları tekrar sor
    }

    /** Bilgisayardan tetiklenen izin isteği: eksikleri sorar ve güncel durumu bildirir. */
    void izinIste(DataOutputStream out) throws Exception {
        izinleriSor();
        String[] eksik = eksikIzinler();
        JSONArray dizi = new JSONArray();
        for (String e : eksik) dizi.put(e);
        cerceve(out, new JSONObject().put("eksik", dizi).put("sayi", eksik.length).toString().getBytes(UTF8));
    }

    // ------------------------------------------------------------------ dosyalar
    /** Android 11+ : "tüm dosyalara erişim" (MANAGE_EXTERNAL_STORAGE). Öncesi: READ_EXTERNAL_STORAGE. */
    boolean tumDosyaIzni() {
        if (Build.VERSION.SDK_INT >= 30) return Environment.isExternalStorageManager();
        if (Build.VERSION.SDK_INT < 23) return true;
        return checkSelfPermission(android.Manifest.permission.READ_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED;
    }

    /** arg "iste" ise telefonda izin ekranını açar (kullanıcı onayı burada verilir), "durum" ise yalnızca bildirir. */
    void dosyaIzni(DataOutputStream out, String arg) throws Exception {
        boolean izin = tumDosyaIzni();
        boolean ekran = false;
        if (!izin && arg.startsWith("iste") && Build.VERSION.SDK_INT >= 30) {
            durum = "Telefonda 'Tüm dosyalara erişim' onayı bekleniyor...";
            guncelle();
            ekran = izinEkrani();
        }
        cerceve(out, new JSONObject().put("izin", izin).put("ekran", ekran)
                .put("sdk", Build.VERSION.SDK_INT).toString().getBytes(UTF8));
    }

    /** Sistemdeki "Tüm dosyalara erişim" ekranını açar; kullanıcı izni oradan verir. */
    boolean izinEkrani() {
        final boolean[] acildi = {false};
        final boolean[] bitti = {false};
        runOnUiThread(new Runnable() {
            public void run() {
                try {
                    startActivity(new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                            Uri.parse("package:" + getPackageName())));
                    acildi[0] = true;
                } catch (Exception e) {
                    try {
                        startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION));
                        acildi[0] = true;
                    } catch (Exception ignored) { }
                }
                bitti[0] = true;
            }
        });
        for (int i = 0; i < 60 && !bitti[0]; i++) {
            try { Thread.sleep(50); } catch (InterruptedException ignored) { }
        }
        return acildi[0];
    }

    /** Depolama kökleri: dahili bellek ve (varsa) takılı SD kart. */
    void kokler(DataOutputStream out) throws Exception {
        LinkedHashSet<String> yollar = new LinkedHashSet<String>();
        File birincil = Environment.getExternalStorageDirectory();
        if (birincil != null) yollar.add(birincil.getAbsolutePath());
        try {
            for (File f : getExternalFilesDirs(null)) {
                if (f == null) continue;
                String y = f.getAbsolutePath();
                int k = y.indexOf("/Android/data");
                if (k > 0) yollar.add(y.substring(0, k));
            }
        } catch (Exception ignored) { }
        boolean ilk = true;
        for (String y : yollar) {
            File d = new File(y);
            JSONObject j = new JSONObject();
            j.put("yol", y);
            j.put("ad", d.getName());
            j.put("birincil", ilk);
            j.put("okunabilir", d.canRead());
            try {
                StatFs st = new StatFs(y);
                j.put("toplam", st.getTotalBytes());
                j.put("bos", st.getAvailableBytes());
            } catch (Exception ignored) { }
            cerceve(out, j.toString().getBytes(UTF8));
            ilk = false;
        }
    }

    static String goreli(File kok, File f) {
        String a = f.getAbsolutePath(), k = kok.getAbsolutePath();
        return a.startsWith(k) ? a.substring(k.length()).replaceFirst("^/", "") : a;
    }

    /** Kökün altındaki her klasör ve dosya için bir JSON çerçevesi: y=yol, b=boyut, t=değişim, d=1 klasör, h=hata. */
    void liste(DataOutputStream out, String kokYol) throws Exception {
        File kok = new File(kokYol);
        if (!kok.exists()) {
            hata(out, "Yol bulunamadı: " + kokYol);
            return;
        }
        ArrayDeque<File> yigin = new ArrayDeque<File>();
        HashSet<String> gezilen = new HashSet<String>();
        yigin.push(kok);
        int sayi = 0;
        while (!yigin.isEmpty()) {
            File d = yigin.pop();
            String kanonik;
            try { kanonik = d.getCanonicalPath(); } catch (IOException e) { kanonik = d.getAbsolutePath(); }
            if (!gezilen.add(kanonik)) continue;                 // sembolik bağ döngüsü
            File[] icerik = d.listFiles();
            if (icerik == null) {
                JSONObject j = new JSONObject().put("y", goreli(kok, d)).put("d", 1);
                cerceve(out, j.put("h", d.canRead() ? "listelenemedi" : "izin yok").toString().getBytes(UTF8));
                continue;
            }
            for (File f : icerik) {
                JSONObject j = new JSONObject();
                j.put("y", goreli(kok, f));
                j.put("t", f.lastModified());
                if (f.isDirectory()) {
                    j.put("d", 1);
                    yigin.push(f);
                } else {
                    j.put("b", f.length());
                    if (!f.canRead()) j.put("h", "izin yok");
                }
                cerceve(out, j.toString().getBytes(UTF8));
                if ((++sayi & 511) == 0) {
                    durum = "Dosyalar listeleniyor: " + sayi;
                    guncelle();
                }
            }
        }
    }

    /** Dosya içeriği: ilk çerçeve JSON başlık, sonraki çerçeveler ham bayt. */
    void dosya(DataOutputStream out, String yol) throws Exception {
        File f = new File(yol);
        if (!f.isFile()) {
            hata(out, "Dosya değil veya yok: " + yol);
            return;
        }
        if (!f.canRead()) {
            hata(out, "İzin yok: " + yol);
            return;
        }
        cerceve(out, new JSONObject().put("b", f.length()).put("t", f.lastModified()).toString().getBytes(UTF8));
        FileInputStream in = new FileInputStream(f);
        try {
            byte[] tampon = new byte[64 * 1024];
            int n;
            while ((n = in.read(tampon)) > 0) {
                out.writeInt(n);
                out.write(tampon, 0, n);
                gonderilen += n;
            }
        } finally {
            in.close();
        }
    }

    void hesaplar(DataOutputStream out) throws Exception {
        for (Account a : AccountManager.get(this).getAccounts()) {
            cerceve(out, new JSONObject().put("ad", a.name).put("tur", a.type).toString().getBytes(UTF8));
        }
    }

    void bluetooth(DataOutputStream out) throws Exception {
        BluetoothAdapter ba = BluetoothAdapter.getDefaultAdapter();
        if (ba == null) return;
        for (BluetoothDevice d : ba.getBondedDevices()) {
            JSONObject r = new JSONObject();
            r.put("ad", d.getName());
            r.put("adres", d.getAddress());
            try { r.put("tur", d.getBluetoothClass().getMajorDeviceClass()); } catch (Exception ignored) { }
            cerceve(out, r.toString().getBytes(UTF8));
        }
    }
}
