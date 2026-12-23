#!/usr/bin/env python3
"""
Android Agent - telefona geçici olarak kurulan Ambar Agent uygulamasıyla veri çıkarma.

adb'nin kendi yetkisiyle okunamayan verileri (rehber, takvim, kişi fotoğrafları, MMS ekleri, tüm uygulamaların
gerçek adları ve simgeleri, eşleşmiş Bluetooth cihazları, tarayıcı geçmişi ve yer imleri, kullanıcı sözlüğü,
medya dosyası üstverisi, RCS mesajları, Wi-Fi erişim noktaları, sistem ayarları) uygulama izniyle okur.

Telefondaki TÜM dosyalar da (dahili bellek ve takılı SD kart) ajan üzerinden çekilebilir. Bunun için Android 11 ve
sonrasında kullanıcının telefonda "Tüm dosyalara erişim" iznini onaylaması gerekir: ajan izin ekranını açar,
bilgisayar onay verilene kadar bekler. İzin verilmezse yalnızca okunabilen dosyalar alınır.

Akış:
  1. adb install -r -g ambar_agent.apk   (-g: izinler kurulumda verilir, telefonda tek tek onay gerekmez)
     Telefon USB'den kurulumu engelliyorsa (Xiaomi 'USB ile yükle' kapalı vb.) APK telefonun İndirilenler
     klasörüne kopyalanır, kullanıcı elle kurar, program kurulumu bekler ve APK'yı telefondan siler.
  2. am start ... --es anahtar <rastgele>  (telefonda "Ambar Agent - veri aktarılıyor" ekranı görünür)
  3. adb forward tcp:N localabstract:ambar_agent  -> yalnızca USB üzerinden, oturum anahtarıyla bağlantı
  4. veriler okunur: ham satırlar agent/ham/*.jsonl, inceleme programının biçimi kayitlar/*.json
  5. agent kapatılır ve kaldırılır (pm uninstall)

Ajanın internet izni yoktur; veri yalnızca USB kablosu üzerinden çıkar. Telefondaki hiçbir veri değiştirilmez.
"""
import json
import os
import secrets
import socket
import struct
import time
from pathlib import Path

import ambar as core

PAKET = "com.ambar.agent"
ETKINLIK = f"{PAKET}/.Ana"
SOKET = "ambar_agent"
IZINLER = ["READ_CONTACTS", "READ_CALL_LOG", "READ_SMS", "READ_CALENDAR", "GET_ACCOUNTS", "READ_PHONE_STATE",
           "READ_PHONE_NUMBERS", "READ_EXTERNAL_STORAGE", "READ_MEDIA_IMAGES", "READ_MEDIA_VIDEO", "READ_MEDIA_AUDIO",
           "ACCESS_MEDIA_LOCATION", "BLUETOOTH_CONNECT", "ACCESS_WIFI_STATE", "ACCESS_FINE_LOCATION",
           "ACCESS_COARSE_LOCATION", "NEARBY_WIFI_DEVICES"]


# Aynı veri markaya göre farklı sağlayıcılarda durur: sırayla denenir, yanıt vereni kullanılır.
TARAYICI_URI = [("content://browser/bookmarks", "Android Tarayıcı"),
                ("content://com.android.browser/bookmarks", "Android Tarayıcı"),
                ("content://com.sec.android.app.sbrowser.browser/bookmarks", "Samsung Internet"),
                ("content://com.android.chrome.browser/bookmarks", "Chrome")]
ARAMA_URI = [("content://browser/searches", "Android Tarayıcı")]
SOZLUK_URI = [("content://user_dictionary/words", "Kullanıcı sözlüğü")]
MEDYA_URI = [("goruntu", "content://media/external/images/media"),
             ("video", "content://media/external/video/media"),
             ("ses", "content://media/external/audio/media"),
             ("indirilen", "content://media/external/downloads")]
# RCS (Rich Communication Services): Samsung ve bazı ROM'lar sağlayıcı açar.
# Google Mesajlar RCS'yi yalnızca kendi veritabanında tutar; root olmadan okunamaz.
RCS_URI = [("content://im/chat", "RCS sohbet"), ("content://im/message", "RCS mesaj"),
           ("content://im/messages", "RCS mesaj"), ("content://rcs/message", "RCS mesaj"),
           ("content://rcs/chat", "RCS sohbet"), ("content://com.samsung.rcs/message", "RCS mesaj")]
AYAR_URI = [("global", "content://settings/global"), ("secure", "content://settings/secure"),
            ("system", "content://settings/system")]
# Not uygulamaları: markaya göre değişir, sırayla denenir (dışa açık olmayanlar yanıt vermez)
NOT_URI = [("content://notes/note", "Xiaomi Notlar"), ("content://com.miui.notes/note", "Xiaomi Notlar"),
           ("content://com.miui.notes.provider/note", "Xiaomi Notlar"),
           ("content://notes/folder", "Xiaomi Notlar (klasör)"),
           ("content://com.android.notes/note", "Notlar"),
           ("content://com.coloros.note/note", "ColorOS Notlar"),
           ("content://com.nearme.note/note", "ColorOS Notlar"),
           ("content://com.samsung.android.app.notes.provider/note", "Samsung Notes"),
           ("content://com.vivo.notes/note", "Vivo Notlar"),
           ("content://com.huawei.notepad/note", "Huawei Notlar")]


class AgentHatasi(RuntimeError):
    pass


def apk_yolu() -> Path | None:
    for p in (core.PAKET_DIR / "agent" / "ambar_agent.apk", core.SCRIPT_DIR / "agent" / "ambar_agent.apk"):
        if p.exists():
            return p
    return None


KURULUM_HATALARI = {
    "INSTALL_FAILED_USER_RESTRICTED": "Telefon USB üzerinden uygulama kurulmasına izin vermiyor. Xiaomi/Redmi/POCO: "
                                      "Geliştirici seçenekleri > 'USB ile yükle' açılmalı (Mi hesabı gerekir). "
                                      "Diğer markalar: telefonda çıkan kurulum onayını kabul edin.",
    "INSTALL_FAILED_VERIFICATION_FAILURE": "Google Play Protect kurulumu engelledi. Telefonda çıkan uyarıda "
                                           "'Yine de yükle'ye basın veya Play Protect'te 'Uygulamaları tara'yı geçici kapatın.",
    "INSTALL_FAILED_OLDER_SDK": "Telefonun Android sürümü çok eski (Android 5.0 veya üstü gerekir).",
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "Telefonda farklı imzalı eski bir Ambar Agent var; önce kaldırılıyor.",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "Telefonda yeterli boş alan yok.",
}


ELLE_APK = "/sdcard/Download/AmbarAgent.apk"        # elle kurulum için telefona kopyalanan dosya


def _izin_bayragi_reddedildi(cikti: str) -> bool:
    """`adb install -g` bazı ROM'larda (Android 15 / HyperOS) kabuğa kapalıdır."""
    b = cikti.upper()
    return "GRANT_ALL_REQUESTED_PERMISSIONS" in b or "GRANT_RUNTIME_PERMISSIONS" in b        # elle kurulum için telefona kopyalanan dosya


def kurulu_mu() -> bool:
    """Ambar Agent telefonda kurulu mu?"""
    return PAKET in (core.adb("shell", f"pm list packages {PAKET}").stdout or "")


def apk_telefona_kopyala(apk: Path | None = None) -> str:
    """APK'yı telefonun İndirilenler klasörüne kopyalar (elle kurulum için). Telefona yazılan tek dosyadır."""
    apk = apk or apk_yolu()
    if not apk:
        raise AgentHatasi("ambar_agent.apk bulunamadı (agent/derle.py ile derlenmeli).")
    r = core.adb("push", str(apk), ELLE_APK)
    cikti = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 and "1 file pushed" not in cikti:
        raise AgentHatasi(f"APK telefona kopyalanamadı:\n{cikti.strip()[-300:]}")
    return ELLE_APK


def apk_telefondan_sil():
    """Elle kurulum için kopyalanan APK'yı telefondan siler (başka hiçbir dosyaya dokunulmaz)."""
    core.adb("shell", f"rm -f {core._q(ELLE_APK)}")


def kurulum_ekrani_ac():
    """Telefonda APK'nın kurulum ekranını açmayı dener (her ROM'da çalışmaz; çalışmazsa kullanıcı elle açar)."""
    for komut in (f"am start -a android.intent.action.VIEW -t application/vnd.android.package-archive "
                  f"-d file://{ELLE_APK} --grant-read-uri-permission",
                  f"am start -a android.intent.action.INSTALL_PACKAGE -d file://{ELLE_APK}"):
        r = core.adb("shell", komut)
        if "Error" not in (r.stdout or "") + (r.stderr or ""):
            return True
    return False


def elle_kurulum(bekle=900) -> bool:
    """
    APK'yı telefona kopyalar ve kullanıcının elle kurmasını bekler.

    Telefon USB üzerinden kuruluma izin vermediğinde kullanılır (Xiaomi/Redmi/POCO'da 'USB ile yükle'
    Mi hesabı istediği için çoğu zaman açılamaz). Kurulum görülünce APK telefondan silinir.
    """
    yol = apk_telefona_kopyala()
    print("\n>>> TELEFONA BAKIN: Ambar Agent elle kurulacak.")
    print(f"    1) Kurulum ekranı açılmazsa telefonda 'Dosyalar' > 'İndirilenler' > "
          f"'{Path(yol).name}' dosyasına dokunun.")
    print("    2) 'Yükle' / 'Yine de yükle' deyin (Play Protect uyarısı çıkabilir).")
    print("    3) Kurulum bitince bu program kendiliğinden devam eder.")
    kurulum_ekrani_ac()
    son = time.time() + bekle
    while time.time() < son:
        if kurulu_mu():
            print("    Ambar Agent kuruldu.")
            apk_telefondan_sil()
            return True
        core.ilerleme(None, f"Telefonda kurulum bekleniyor ({int(son - time.time())} sn)")
        time.sleep(2)
    apk_telefondan_sil()
    return False


class Agent:
    def __init__(self):
        self.sok = None
        self.port = None
        self.anahtar = secrets.token_hex(16)

    # -- kurulum
    def izinleri_ver(self):
        """İzinleri tek tek verir (kurulumda -g ile verilmemişse de çalışır; olmayanlar sessizce geçilir)."""
        for izin in IZINLER:
            core.adb("shell", f"pm grant {PAKET} android.permission.{izin}")

    def kur(self, elle=True, bekle=900):
        """
        Ajanı kurar.

        Önce `adb install -r -g` denenir (izinler kurulumda verilir). Bazı ROM'lar (Android 15 / HyperOS)
        kabuğa bu bayrağı kullandırmaz; o zaman `-g` olmadan kurulur ve izinler sonradan tek tek verilir.
        Telefon USB üzerinden kuruluma hiç izin vermiyorsa (elle=True) APK telefona kopyalanır, kullanıcı
        elle kurar; kurulum görülünce APK telefondan silinir.
        """
        apk = apk_yolu()
        if not apk:
            raise AgentHatasi("ambar_agent.apk bulunamadı (agent/derle.py ile derlenmeli).")
        self.elle_kuruldu = False
        mesaj = "Ambar Agent kurulamadı."
        for bayraklar in (["-r", "-g"], ["-r"]):
            for deneme in range(2):
                r = core.adb("install", *bayraklar, str(apk))
                cikti = (r.stdout or "") + (r.stderr or "")
                if "Success" in cikti:
                    self.izinleri_ver()
                    depolama_izni_ver()          # "tüm dosyalara erişim": mümkünse şimdiden verilsin
                    return
                kod = next((k for k in KURULUM_HATALARI if k in cikti), None)
                if kod == "INSTALL_FAILED_UPDATE_INCOMPATIBLE" and deneme == 0:
                    core.adb("uninstall", PAKET)
                    continue
                mesaj = KURULUM_HATALARI.get(kod, f"Ambar Agent kurulamadı:\n{cikti.strip()[-400:]}")
                if "-g" in bayraklar and _izin_bayragi_reddedildi(cikti):
                    print("    Telefon kurulumda izin vermeye izin vermiyor; izinler kurulumdan sonra verilecek.")
                break                       # bu bayraklarla olmadı, varsa sonraki denensin
        if not elle:
            raise AgentHatasi(mesaj)
        print(f">>> USB üzerinden kurulamadı: {mesaj}")
        print(">>> Elle kuruluma geçiliyor.")
        if not elle_kurulum(bekle):
            raise AgentHatasi(mesaj + "\n\nElle kurulum da tamamlanmadı (süre doldu).")
        self.elle_kuruldu = True
        self.izinleri_ver()
        depolama_izni_ver()

    def baslat(self):
        core.adb("shell", "input keyevent KEYCODE_WAKEUP")
        r = core.adb("shell", f"am start -W -n {ETKINLIK} --es anahtar {self.anahtar}")
        if "Error" in (r.stdout or "") + (r.stderr or ""):
            raise AgentHatasi(f"Ambar Agent başlatılamadı:\n{(r.stdout or '') + (r.stderr or '')}")
        self.port = int((core.adb("forward", "tcp:0", f"localabstract:{SOKET}").stdout or "0").strip() or 0)
        if not self.port:
            raise AgentHatasi("adb yönlendirmesi kurulamadı.")
        son = None
        for _ in range(40):                 # ajan soketi açana kadar bekle
            try:
                s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                s.settimeout(300)
                s.sendall((self.anahtar + "\n").encode())
                self.sok = s
                bilgi = self.json("bilgi")
                if bilgi and "_hata" not in bilgi[0]:
                    return bilgi[0]
                son = bilgi
                s.close()
            except (OSError, AgentHatasi) as e:
                son = e
            time.sleep(0.5)
        raise AgentHatasi(f"Ambar Agent'a bağlanılamadı ({son}). Telefonun kilidi açık mı?")

    # -- protokol
    def _oku(self, n):
        b = bytearray()
        while len(b) < n:
            p = self.sok.recv(n - len(b))
            if not p:
                raise AgentHatasi("Bağlantı koptu (kablo çıkmış veya telefon kilitlenmiş olabilir).")
            b += p
        return bytes(b)

    def cerceveler(self, komut):
        self.sok.sendall((komut + "\n").encode("utf-8"))
        while True:
            n = struct.unpack(">i", self._oku(4))[0]
            if n == 0:
                return
            yield self._oku(n)

    def json(self, komut):
        return [json.loads(c) for c in self.cerceveler(komut)]

    def akis(self, uri) -> bytes:
        parca = list(self.cerceveler(f"akis {uri}"))
        if len(parca) == 1 and parca[0][:9] == b'{"_hata":':
            return b""
        return b"".join(parca)

    def dosya_izni(self, iste=False) -> dict:
        """Telefondaki "tüm dosyalara erişim" izninin durumu; iste=True ise telefonda izin ekranını açar."""
        y = self.json(f"dosya_izni {'iste' if iste else 'durum'}")
        return y[0] if y else {}

    def dosya_indir(self, uzak: str, yerel: Path) -> tuple[int, str | None]:
        """Tek dosyayı ajandan indirir. (yazilan_bayt, hata) döndürür; hatada dosya oluşturulmaz."""
        yerel.parent.mkdir(parents=True, exist_ok=True)
        gecici = yerel.with_name(yerel.name + ".ambar_parca")
        baslik, yazilan = None, 0
        try:
            with open(gecici, "wb") as f:
                for c in self.cerceveler(f"dosya {uzak}"):
                    if baslik is None:                      # ilk çerçeve: JSON başlık
                        try:
                            baslik = json.loads(c.decode("utf-8", "replace"))
                        except ValueError:
                            baslik = {}
                        if "_hata" in baslik:
                            return 0, baslik["_hata"]
                        continue
                    f.write(c)
                    yazilan += len(c)
        except Exception as e:
            gecici.unlink(missing_ok=True)
            raise e
        beklenen = int((baslik or {}).get("b", -1))
        if beklenen >= 0 and yazilan > beklenen:            # sonda hata çerçevesi gelmiş olabilir
            with open(gecici, "r+b") as f:
                f.truncate(beklenen)
            yazilan = beklenen
        if beklenen >= 0 and yazilan < beklenen:
            gecici.unlink(missing_ok=True)
            return 0, f"eksik aktarıldı ({yazilan}/{beklenen} bayt)"
        gecici.replace(yerel)
        t = int((baslik or {}).get("t", 0))
        if t > 0:
            try:
                os.utime(yerel, (t / 1000, t / 1000))
            except OSError:
                pass
        return yazilan, None

    def bitir(self, kaldir: bool = True):
        try:
            if self.sok:
                list(self.cerceveler("bitir"))
                self.sok.close()
        except Exception:
            pass
        if self.port:
            core.adb("forward", "--remove", f"tcp:{self.port}")
        core.adb("shell", f"am force-stop {PAKET}")
        apk_telefondan_sil()                    # elle kurulumdan kalan APK varsa telefondan silinir
        if not kaldir:
            return False
        r = core.adb("uninstall", PAKET)
        return "Success" in (r.stdout or "")


# ----------------------------------------------------------------- çıkarma
def _jsonl(yol: Path, satirlar):
    yol.parent.mkdir(parents=True, exist_ok=True)
    with open(yol, "w", encoding="utf-8") as f:
        for r in satirlar:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _kaldirilsin_mi(soru, oneri: bool = True) -> bool:
    """
    İşlem sonunda ajanın kaldırılıp kaldırılmayacağı. soru=None ise kaldırılır.

    oneri=False: izinler telefonda elle verildi; ajan kaldırılırsa o onaylar da silinir ve sonraki
    çıkarmada baştan istenir. Bu durumda kullanıcıya "telefonda bıraksak mı" diye önerilir.
    """
    if soru is None:
        return True
    try:
        try:
            return bool(soru(oneri))
        except TypeError:
            return bool(soru())
    except Exception:
        return True                              # soru sorulamadıysa telefonda iz bırakma


def _hata_mi(satirlar):
    return len(satirlar) == 1 and "_hata" in satirlar[0]


def _b64(v):
    import base64
    return base64.b64decode(v[7:]) if isinstance(v, str) and v.startswith("base64:") else None


def _dene(ag: Agent, uri: str):
    """Tek bir içerik sağlayıcıyı dener: (satırlar, hata) döndürür."""
    try:
        satir = ag.json(f"sorgu {uri}")
    except AgentHatasi:
        raise
    except Exception as e:                      # bozuk JSON vb.
        return None, f"{type(e).__name__}: {e}"[:140]
    if _hata_mi(satir):
        return None, satir[0]["_hata"][:140]
    return satir, None


def _ms(v):
    """Sağlayıcıdan gelen zamanı ms'ye çevirir (saniye olarak gelenler de olur)."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n * 1000 if 0 < n < 10 ** 11 else n


def tarayici_oku(ag: Agent, ham: Path, notlar: list):
    """Tarayıcı yer imleri ve gezinme geçmişi (eski Browser sağlayıcısı; Chrome kendi verisini paylaşmaz)."""
    kayit, ham_satir = [], []
    for uri, uygulama in TARAYICI_URI:
        satir, hata = _dene(ag, uri)
        if satir is None:
            continue
        for r in satir:
            ham_satir.append(dict(r, _uri=uri))
            kayit.append({"uygulama": uygulama, "baslik": r.get("title"), "url": r.get("url"),
                          "ziyaret": _ms(r.get("date")), "olusturma": _ms(r.get("created")),
                          "ziyaret_sayisi": r.get("visits"),
                          "tur": "Yer imi" if str(r.get("bookmark")) == "1" else "Geçmiş"})
    for uri, uygulama in ARAMA_URI:
        satir, _ = _dene(ag, uri)
        for r in satir or []:
            ham_satir.append(dict(r, _uri=uri))
            kayit.append({"uygulama": uygulama, "baslik": r.get("search"), "url": None,
                          "ziyaret": _ms(r.get("date")), "tur": "Arama"})
    if ham_satir:
        _jsonl(ham / "tarayici.jsonl", ham_satir)
    elif not kayit:
        notlar.append("tarayici: sağlayıcı yanıt vermedi (Android 6+ tarayıcı verisini paylaşmaz)")
    return kayit


def sozluk_oku(ag: Agent, ham: Path, notlar: list):
    """Kullanıcı sözlüğü: klavyeye eklenen kelimeler."""
    kayit, ham_satir = [], []
    for uri, _ in SOZLUK_URI:
        satir, hata = _dene(ag, uri)
        if satir is None:
            notlar.append(f"sozluk: {hata}")
            continue
        for r in satir:
            ham_satir.append(dict(r, _uri=uri))
            kayit.append({"kelime": r.get("word"), "kisayol": r.get("shortcut"),
                          "sik_kullanim": r.get("frequency"), "dil": r.get("locale"),
                          "uygulama": r.get("appid")})
    if ham_satir:
        _jsonl(ham / "sozluk.jsonl", ham_satir)
    return kayit


def medya_oku(ag: Agent, ham: Path, notlar: list):
    """MediaStore üstverisi: fotoğraf/video/ses dosyalarının tarih, konum, süre ve çözünürlük bilgisi."""
    kayit, ham_satir = [], []
    for tur, uri in MEDYA_URI:
        satir, hata = _dene(ag, uri)
        if satir is None:
            notlar.append(f"medya ({tur}): {hata}")
            continue
        for r in satir:
            ham_satir.append(dict(r, _tur=tur))
            kayit.append({"tur": tur, "ad": r.get("_display_name") or r.get("title"), "yol": r.get("_data"),
                          "mime": r.get("mime_type"), "boyut": r.get("_size"),
                          "eklenme": _ms(r.get("date_added")), "degistirme": _ms(r.get("date_modified")),
                          "cekilme": _ms(r.get("datetaken")), "sure": r.get("duration"),
                          "genislik": r.get("width"), "yukseklik": r.get("height"),
                          "enlem": r.get("latitude"), "boylam": r.get("longitude"),
                          "album": r.get("album") or r.get("bucket_display_name"), "sanatci": r.get("artist"),
                          "silinmis": "Evet" if str(r.get("is_trashed")) == "1" else None,
                          "sahip": r.get("owner_package_name")})
    if ham_satir:
        _jsonl(ham / "medya.jsonl", ham_satir)
    return kayit


def rcs_oku(ag: Agent, ham: Path, notlar: list):
    """RCS mesajları (Samsung ve bazı ROM'lar). Google Mesajlar RCS'yi paylaşmaz: root gerekir."""
    kayit, ham_satir = [], []
    for uri, etiket in RCS_URI:
        satir, hata = _dene(ag, uri)
        if not satir:
            continue
        for r in satir:
            ham_satir.append(dict(r, _uri=uri))
            metin = r.get("body") or r.get("text") or r.get("message_body")
            numara = r.get("address") or r.get("remote_uri") or r.get("sender") or r.get("recipients")
            yon = r.get("msg_box") or r.get("type") or r.get("direction")
            kayit.append({"kaynak": etiket, "numara": numara, "metin": metin,
                          "tarih": _ms(r.get("date") or r.get("timestamp") or r.get("time")),
                          "yon": {"1": "Gelen", "2": "Giden"}.get(str(yon), yon),
                          "okundu": r.get("read"), "konusma": r.get("thread_id") or r.get("conversation_id"),
                          "ek": r.get("content_uri") or r.get("file_path"), "uri": uri})
    if ham_satir:
        _jsonl(ham / "rcs.jsonl", ham_satir)
    else:
        notlar.append("rcs: sağlayıcı bulunamadı (Google Mesajlar RCS verisi root olmadan okunamaz)")
    return kayit


def sim_oku(ag: Agent, ham: Path, notlar: list):
    """
    SIM abonelikleri (maskesiz). Telefonun dumpsys çıktısı Android 14+ üzerinde numarayı, ICCID ve IMSI'yi
    maskeler; uygulama izniyle okunduğunda bu alanlar açık gelir. ICCID/IMSI Android 10 ve sonrasında
    yalnızca ayrıcalıklı uygulamalara açıktır: gelmeyen alanlar boş bırakılır.
    """
    satir = ag.json("sim")
    kayit = [r for r in satir if "_hata" not in r]
    for r in satir:
        if "_hata" in r:
            notlar.append(f"sim: {r['_hata'][:140]}")
    for r in kayit:                                    # alan adlarını dumpsys biçimine yaklaştır
        r.setdefault("number", r.get("line1"))
        r.setdefault("iccId", r.get("iccIdTm"))
        r.setdefault("carrierName", r.get("operatorName") or r.get("networkName"))
        r.setdefault("countryIso", r.get("countryIso2"))
        if r.get("operator") and not (r.get("mcc") and r.get("mnc")):
            r["mcc"], r["mnc"] = r["operator"][:3], r["operator"][3:]
    if kayit:
        _jsonl(ham / "sim.jsonl", kayit)
    return kayit


def not_oku(ag: Agent, ham: Path, notlar: list):
    """
    Telefondaki not uygulamasının içerik sağlayıcısından notlar.

    Not uygulamaları sağlayıcılarını genelde dışa kapatır; yanıt veren olursa notlar yedek almadan
    doğrudan okunur, olmazsa MIUI yedeği (MiBackup) yöntemi kullanılır. Hangi sağlayıcının yanıt
    verdiği okunamayanlar.txt'ye yazılır.
    """
    kayit, ham_satir, calisan = [], [], []
    for uri, uygulama in NOT_URI:
        satir, hata = _dene(ag, uri)
        if satir is None:
            continue
        calisan.append(uri)
        for r in satir:
            ham_satir.append(dict(r, _uri=uri))
            metin = (r.get("content") or r.get("note") or r.get("snippet") or r.get("text")
                     or r.get("title") or "")
            if not str(metin).strip():
                continue
            kayit.append({"metin": str(metin),
                          "olusturma": _ms(r.get("created_date") or r.get("created") or r.get("createdTime")),
                          "degistirme": _ms(r.get("modified_date") or r.get("modified") or r.get("date")
                                            or r.get("lastModifiedTime")),
                          "baslik": r.get("title"), "klasor": r.get("folder_id"), "uygulama": uygulama,
                          "kaynak": uri})
    if ham_satir:
        _jsonl(ham / "notlar.jsonl", ham_satir)
    if not calisan:
        notlar.append("notlar: hiçbir not sağlayıcısı yanıt vermedi "
                      "(not uygulamaları verisini paylaşmaz; MIUI Yedeği yöntemini kullanın)")
    return kayit


def wifi_oku(ag: Agent, ham: Path, notlar: list):
    """Wi-Fi erişim noktaları: bağlı ağ, kayıtlı ağlar (Android 10 öncesi) ve çevrede görünen ağlar."""
    satir = ag.json("wifi")
    kayit = [r for r in satir if "_hata" not in r]
    for r in satir:
        if "_hata" in r:
            notlar.append(f"wifi: {r['_hata'][:140]}")
    if kayit:
        _jsonl(ham / "wifi.jsonl", kayit)
    KAYNAK = {"bagli": "Bağlı", "kayitli": "Kayıtlı", "cevrede": "Çevrede"}
    for r in kayit:
        r["kaynak"] = KAYNAK.get(r.get("kaynak"), r.get("kaynak"))
    return kayit


def ayarlar_oku(ag: Agent, ham: Path, notlar: list):
    """Sistem ayarları (Settings.Global/Secure/System): cihaz adı, saat dilimi, geliştirici seçenekleri vb."""
    hepsi = []
    for bolum, uri in AYAR_URI:
        satir, hata = _dene(ag, uri)
        if satir is None:
            notlar.append(f"ayarlar ({bolum}): {hata}")
            continue
        for r in satir:
            hepsi.append({"bolum": bolum, "anahtar": r.get("name"), "deger": r.get("value")})
    if hepsi:
        _jsonl(ham / "ayarlar.jsonl", hepsi)
    return hepsi


def apk_cek(ag: Agent, oturum: Path, uygulamalar: list, hatalar: list):
    """Yüklü uygulamaların APK dosyalarını ajan üzerinden çeker (Oxygen'deki 'Application files')."""
    klasor = oturum / "apk"
    alinan = 0
    toplam = len([u for u in uygulamalar if u.get("apk")])
    for i, u in enumerate(uygulamalar):
        yol = u.get("apk")
        if not yol:
            continue
        hedef = klasor / core.guvenli_ad(u["paket"]) / Path(yol).name
        try:
            if hedef.exists() and hedef.stat().st_size > 0:
                alinan += 1
                continue
            n, hata = ag.dosya_indir(yol, hedef)
        except AgentHatasi:
            raise
        except OSError as e:
            n, hata = 0, str(e)[:120]
        if hata:
            hatalar.append(f"{yol}  ({hata})")
        else:
            alinan += 1
        if i % 10 == 0:
            core.ilerleme(None, f"Agent: APK {alinan}/{toplam}")
    return alinan


def depolama_izni_ver() -> bool:
    """
    "Tüm dosyalara erişim" iznini adb üzerinden verir (appops).

    MANAGE_EXTERNAL_STORAGE bir çalışma zamanı izni değil, bir "app op"tur: `pm grant` ile verilemez ama
    adb kabuğu UPDATE_APP_OPS_STATS iznine sahip olduğu için `appops set` çoğu cihazda çalışır ve telefonda
    onay ekranı gerekmez. Çalışmazsa kullanıcı onayına düşülür.
    """
    for komut in (f"appops set {PAKET} MANAGE_EXTERNAL_STORAGE allow",
                  f"cmd appops set {PAKET} MANAGE_EXTERNAL_STORAGE allow"):
        r = core.adb("shell", komut)
        cikti = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode == 0 and not any(x in cikti for x in ("Error", "Exception", "Permission Denial", "Usage:")):
            return True
    return False


# Veri okumak için gereken, kullanıcı onayı isteyen izinler (hangisi eksikse o veri alınamaz)
GEREKLI_IZINLER = {"READ_CONTACTS": "rehber", "READ_CALL_LOG": "çağrı kaydı", "READ_SMS": "SMS/MMS",
                   "READ_CALENDAR": "takvim", "GET_ACCOUNTS": "hesaplar", "READ_PHONE_STATE": "SIM bilgisi",
                   "READ_PHONE_NUMBERS": "SIM numarası", "READ_MEDIA_IMAGES": "fotoğraf üstverisi",
                   "READ_MEDIA_VIDEO": "video üstverisi", "READ_MEDIA_AUDIO": "ses üstverisi",
                   "BLUETOOTH_CONNECT": "Bluetooth cihazları"}


def saglayici_hesaplari(*satir_listeleri) -> list[dict]:
    """
    İçerik sağlayıcılarındaki hesap adları (account_name / account_type).

    AccountManager, Android 8'den beri yalnızca görünürlüğü açık hesapları verir (Facebook, Instagram
    gibi uygulamalar kendi hesaplarını gizler). Rehber ve takvim sağlayıcılarındaki satırlar ise hesabı
    MASKESİZ taşır; telefonun 'dumpsys account' çıktısındaki maskeli kayıtlar bunlarla tamamlanır.
    """
    gorulen, out = set(), []
    for satirlar in satir_listeleri:
        for r in satirlar or []:
            ad = (r.get("account_name") or "").strip()
            tur = (r.get("account_type") or "").strip()
            if not ad or "*" in ad or (ad.lower(), tur) in gorulen:
                continue
            if tur.upper() == "LOCAL" or ad.lower().startswith("account_name"):
                continue                     # yerel takvim/rehber: gerçek bir hesap değil
            gorulen.add((ad.lower(), tur))
            out.append({"ad": ad, "tur": tur, "kaynak": "sağlayıcı (rehber/takvim)"})
    return out


def eksik_izinler(bilgi: dict) -> list[str]:
    """Ajanın bildirdiği izin durumundan, veri için gereken ama verilmemiş olanlar."""
    izin = bilgi.get("izinler") or {}
    eksik = []
    for tam, verildi in izin.items():
        kisa = tam.split(".")[-1]
        if kisa in GEREKLI_IZINLER and not verildi:
            eksik.append(kisa)
    return eksik


def izinleri_sagla(ag: Agent, bilgi: dict, bekleme=240) -> tuple[dict, list[str], str]:
    """
    Çıkarmadan önce izinleri tamamlar. (güncel bilgi, hâlâ eksik olanlar) döndürür.

    Önce adb ile verilmeye çalışılır. Bazı ROM'larda (Android 15 / HyperOS) adb kabuğunda
    GRANT_RUNTIME_PERMISSIONS bulunmaz; ne 'adb install -g' ne de 'pm grant' çalışır. O zaman ajan
    izinleri telefonda kullanıcıya sorar ve program onay verilene kadar bekler. Böylece izinsiz
    başlayıp boş veri toplanmaz.
    """
    eksik = eksik_izinler(bilgi)
    if not eksik:
        return bilgi, [], "zaten vardı"
    ag.izinleri_ver()                                   # adb ile dene (çoğu cihazda yeter)
    bilgi = ag.json("bilgi")[0]
    eksik = eksik_izinler(bilgi)
    if not eksik:
        print("    İzinler adb ile verildi.")
        return bilgi, [], "adb"
    veriler = sorted({GEREKLI_IZINLER[x] for x in eksik})
    print(f"\n>>> TELEFONA BAKIN: {len(eksik)} izin onayı gerekiyor ({', '.join(veriler)}).")
    print("    Bu cihaz izinleri adb ile vermeye kapalı; ekranda çıkan pencerelerde 'İzin ver' deyin.")
    try:
        ag.json("izin_iste")                            # ajan izin pencerelerini açar (sürüm 4+)
    except Exception:
        pass
    izin_ekrani_ac()                                    # pencere çıkmazsa: uygulama izin ayarları
    son = time.time() + bekleme
    while time.time() < son and eksik:
        time.sleep(2)
        try:
            bilgi = ag.json("bilgi")[0]
        except AgentHatasi:
            raise
        except Exception:
            continue
        eksik = eksik_izinler(bilgi)
        core.ilerleme(None, f"Telefonda izin bekleniyor ({len(eksik)} izin, {int(son - time.time())} sn)")
    if eksik:
        print(f"    UYARI: hâlâ verilmeyen izinler: {', '.join(eksik)} "
              f"({', '.join(sorted({GEREKLI_IZINLER[x] for x in eksik}))} alınamayacak).")
    else:
        print("    Tüm izinler verildi (telefonda onaylandı).")
    return bilgi, eksik, "kullanıcı onayı"


def izin_ekrani_ac() -> bool:
    """Telefonda Ambar Agent'ın izin ekranını açar (izin pencereleri çıkmazsa elle onay için)."""
    for komut in (f"am start -a android.intent.action.MAIN -n com.android.settings/"
                  f".applications.appinfo.AppInfoDashboardActivity -e package {PAKET}",
                  f"am start -a android.settings.APPLICATION_DETAILS_SETTINGS -d package:{PAKET}"):
        r = core.adb("shell", komut)
        if "Error" not in (r.stdout or "") + (r.stderr or ""):
            print("    Telefonda uygulama bilgisi ekranı açıldı: İzinler > tümünü açın.")
            return True
    return False


def izin_bekle(ag: Agent, bekleme=300) -> tuple[bool, str]:
    """
    "Tüm dosyalara erişim" iznini sağlar. (izin_var, nasıl) döndürür.

    Önce adb ile (appops) verilmeye çalışılır; olmazsa telefonda izin ekranı açılır ve onay beklenir.
    """
    d = ag.dosya_izni()
    if d.get("izin"):
        return True, "zaten vardı"
    if int(d.get("sdk", 0)) < 30:
        return bool(d.get("izin")), "kurulumda"          # Android 10 ve öncesi
    if depolama_izni_ver() and ag.dosya_izni().get("izin"):
        print("    'Tüm dosyalara erişim' izni adb ile verildi (telefonda onay gerekmedi).")
        return True, "adb (appops)"
    print("\n>>> TELEFONA BAKIN: 'Tüm dosyalara erişim' ekranı açılıyor.")
    print("    Listeden 'Ambar Agent'ı seçip izni AÇIN; çıkarma kendiliğinden sürecek.")
    d = ag.dosya_izni(iste=True)
    if not d.get("ekran"):
        print("    UYARI: izin ekranı açılamadı. Telefonda Ayarlar > Uygulamalar > Ambar Agent >")
        print("           'Tüm dosyalara erişim' iznini elle açabilirsiniz.")
    son = time.time() + bekleme
    while time.time() < son:
        time.sleep(2)
        if ag.dosya_izni().get("izin"):
            print("    İzin verildi, dosyalar okunacak.")
            return True, "kullanıcı onayı"
        core.ilerleme(None, f"Telefonda izin bekleniyor ({int(son - time.time())} sn)")
    print("    İzin verilmedi; yalnızca ajanın okuyabildiği dosyalar alınacak.")
    return False, "verilmedi"


def _kok_klasor(kok: dict) -> str:
    """Telefondaki depolama kökü -> yedek içindeki klasör adı."""
    if kok.get("birincil") or kok.get("yol", "").rstrip("/").endswith("/emulated/0"):
        return "sdcard"
    return "depolama_" + core.guvenli_ad(kok.get("ad") or Path(kok.get("yol", "kart")).name)


def _adb_ile_tamamla(kok_hedef: Path, kok_yol: str, eksik: list, hatalar: list) -> int:
    """
    Ajanın okuyamadığı yolları adb kabuğuyla çekmeyi dener.

    Android 11 ve sonrasında Android/data ve Android/obb uygulamalara kapalıdır (ajan da okuyamaz),
    ancak adb kabuğu çoğu cihazda bu klasörleri okuyabilir. Alınabilenler aynı klasör yapısına eklenir,
    alınamayanlar cekilemeyenler.txt'ye yazılır.
    """
    alinan = 0
    # iç içe girenleri ele: üst klasör zaten denenecekse alt yolları atla
    yollar = sorted({u for u, _rel, _d, _h in eksik})
    kok_olanlar = []
    for u in yollar:
        if not any(u.startswith(k + "/") for k in kok_olanlar):
            kok_olanlar.append(u)
    bilgi = {u: (rel, d) for u, rel, d, _h in eksik}
    for uzak in kok_olanlar:
        rel, klasor_mu = bilgi[uzak]
        yerel = kok_hedef / rel
        print(f"    adb ile deneniyor: {uzak}")
        core.ilerleme(None, f"adb: {uzak}")
        if klasor_mu:
            alt_hatalar = []
            yerel.mkdir(parents=True, exist_ok=True)
            core.guvenli_pull(uzak, yerel, alt_hatalar)
            hatalar.extend(alt_hatalar)
            alinan += sum(1 for _ in yerel.rglob("*") if _.is_file())
        else:
            yerel.parent.mkdir(parents=True, exist_ok=True)
            r = core.adb("pull", "-a", uzak, str(yerel))
            if r.returncode == 0:
                alinan += 1
            else:
                hatalar.append(f"{uzak}  (ajan: izin yok; adb: {(r.stderr or '').strip()[-80:]})")
    return alinan


def dosyalari_cek(ag: Agent, oturum: Path, bekleme=300, izin=None, izin_nasil=None) -> dict:
    """
    Telefondaki tüm dosyaları ajan üzerinden çeker (kullanıcı onayı gerekir).

    Çıktı: <oturum>/sdcard/... (ve varsa depolama_<kart>/...), dosya listesi agent/ham/dosyalar.jsonl,
    alınamayanlar cekilemeyenler.txt. Zaten çekilmiş ve boyutu aynı olan dosyalar atlanır.
    """
    if izin is None:                                  # izin baştan alınmadıysa şimdi istenir
        izin, izin_nasil = izin_bekle(ag, bekleme)
    kokler = [k for k in ag.json("kokler") if "_hata" not in k]
    if not kokler:
        print("    UYARI: depolama kökü bulunamadı, dosyalar alınamıyor.")
        return {"izin": izin, "izin_nasil": izin_nasil, "dosya": 0, "bayt": 0, "alinamayan": 0}

    ham = oturum / "agent" / "ham"
    ham.mkdir(parents=True, exist_ok=True)
    hatalar, toplam_dosya, toplam_bayt, atlanan = [], 0, 0, 0
    listeler = []                                   # (kok, klasor, [(uzak, rel, boyut)], [okunamayanlar])
    with open(ham / "dosyalar.jsonl", "w", encoding="utf-8") as idx:
        for kok in kokler:
            yol, klasor = kok["yol"].rstrip("/"), _kok_klasor(kok)
            core.ilerleme(None, f"Agent: {yol} listeleniyor")
            print(f">>> {yol} listeleniyor...")
            dosyalar, eksik, klasor_sayi, bayt = [], [], 0, 0
            for e in ag.json(f"liste {yol}"):
                if "_hata" in e:
                    hatalar.append(f"{yol}  ({e['_hata']})")
                    continue
                e["kok"] = yol
                idx.write(json.dumps(e, ensure_ascii=False) + "\n")
                rel = e.get("y") or ""
                if e.get("d"):
                    klasor_sayi += 1
                    if e.get("h"):
                        eksik.append((f"{yol}/{rel}", rel, True, e["h"]))
                    continue
                if e.get("h"):
                    eksik.append((f"{yol}/{rel}", rel, False, e["h"]))
                    continue
                b = int(e.get("b") or 0)
                dosyalar.append((f"{yol}/{rel}", rel, b))
                bayt += b
            print(f"    {len(dosyalar)} dosya, {klasor_sayi} klasör, {core.boyut_yaz(bayt)}"
                  + (f"; {len(eksik)} öğe ajana kapalı" if eksik else ""))
            listeler.append((yol, klasor, dosyalar, eksik))
            toplam_bayt += bayt
            toplam_dosya += len(dosyalar)

    print(f">>> Toplam {toplam_dosya} dosya ({core.boyut_yaz(toplam_bayt)}) çekiliyor...")
    alinan_bayt, alinan, son_bildirim = 0, 0, 0.0
    for yol, klasor, dosyalar, _eksik in listeler:
        kok_hedef = oturum / klasor
        for uzak, rel, boyut in dosyalar:
            yerel = kok_hedef / rel
            try:
                if yerel.exists() and yerel.stat().st_size == boyut:
                    atlanan += 1
                    alinan_bayt += boyut
                    continue
                n, hata = ag.dosya_indir(uzak, yerel)
            except AgentHatasi:
                raise
            except OSError as e:                     # Windows'ta geçersiz ad, uzun yol vb.
                n, hata = 0, str(e)[:120]
            if hata:
                hatalar.append(f"{uzak}  ({hata})")
            else:
                alinan += 1
                alinan_bayt += n
            if time.time() - son_bildirim > 1:
                son_bildirim = time.time()
                y = min(99.0, alinan_bayt * 100 / toplam_bayt) if toplam_bayt else None
                core.ilerleme(y, f"Agent: dosyalar {core.boyut_yaz(alinan_bayt)} / {core.boyut_yaz(toplam_bayt)}")
    # Android 11+ : Android/data ve Android/obb uygulamalara kapalıdır, ama adb kabuğu çoğunu okuyabilir.
    adb_alinan = 0
    for yol, klasor, _dosyalar, eksik in listeler:
        if eksik:
            adb_alinan += _adb_ile_tamamla(oturum / klasor, yol, eksik, hatalar)
    if adb_alinan:
        print(f"    Ajana kapalı alanların {adb_alinan} öğesi adb ile tamamlandı.")
    if hatalar:
        with open(oturum / "cekilemeyenler.txt", "a", encoding="utf-8") as f:
            f.write("\n".join(hatalar) + "\n")
        print(f"    UYARI: {len(hatalar)} öğe alınamadı. Liste: cekilemeyenler.txt")
    print(f"    {alinan} dosya alındı" + (f", {atlanan} dosya zaten vardı" if atlanan else "")
          + f" ({core.boyut_yaz(alinan_bayt)})")
    return {"izin": izin, "izin_nasil": izin_nasil, "dosya": alinan, "atlanan": atlanan,
            "bayt": alinan_bayt, "listelenen": toplam_dosya, "alinamayan": len(hatalar),
            "adb_ile": adb_alinan}


def maske_cek(hedef: Path, kaldir_sor=None):
    """
    Yalnızca telefonun maskelediği alanları açmak için kısa bir Ambar Agent oturumu.

    Hesapları AccountManager'dan (tam adresler) ve SIM aboneliklerini TelephonyManager'dan (maskesiz numara,
    operatör, ülke) okur; dosya çekmez. Çıktı normal bir agent çıkarması olduğu için inceleme programı bunu
    aynı cihazın eski yedekleriyle birleştirir ve oradaki maskeli kayıtları çözer. Birkaç saniye sürer.
    """
    bas = core.simdi()
    model = core.cihaz_kontrol()
    oturum = hedef / f"{core.guvenli_ad(model)}_agent_{core.zaman_damgasi()}"
    k, ham = oturum / "kayitlar", oturum / "agent" / "ham"
    k.mkdir(parents=True, exist_ok=True)
    ham.mkdir(parents=True, exist_ok=True)
    notlar, sayilar = [], {}
    ag = Agent()
    print(">>> Ambar Agent telefona kuruluyor (yalnızca maskeli alanlar okunacak)...")
    core.ilerleme(None, "Ambar Agent kuruluyor")
    ag.kur()
    try:
        bilgi = ag.baslat()
        (oturum / "agent" / "bilgi.json").write_text(json.dumps(bilgi, ensure_ascii=False, indent=1),
                                                    encoding="utf-8")
        print(f"    Bağlandı: {bilgi.get('marka')} {bilgi.get('model')} (Android {bilgi.get('android')})")
        core.ilerleme(20, "Agent: izinler")
        bilgi, _eksik, _nasil = izinleri_sagla(ag, bilgi)
        (oturum / "agent" / "bilgi.json").write_text(json.dumps(bilgi, ensure_ascii=False, indent=1),
                                                     encoding="utf-8")
        core.ilerleme(40, "Agent: hesaplar")
        hesap = ag.json("hesaplar")
        if not _hata_mi(hesap):
            (oturum / "agent" / "hesaplar.json").write_text(json.dumps(hesap, ensure_ascii=False, indent=1),
                                                           encoding="utf-8")
            sayilar["hesaplar"] = len(hesap)
            print(f"    {'hesaplar':<14} {len(hesap)} kayıt (maskesiz)")
        else:
            notlar.append(f"hesaplar: {hesap[0]['_hata']}")
        core.ilerleme(70, "Agent: SIM")
        sim = sim_oku(ag, ham, notlar)
        if sim:
            (k / "sim_agent.json").write_text(json.dumps(sim, ensure_ascii=False, indent=1), encoding="utf-8")
            sayilar["sim"] = len(sim)
            print(f"    {'sim':<14} {len(sim)} abonelik (maskesiz)")
        core.hesaplari_al(k)                      # dumpsys kaynakları da kalsın (karşılaştırma için)
    finally:
        kaldirilsin = _kaldirilsin_mi(kaldir_sor)
        core.ilerleme(95, "Ambar Agent kaldırılıyor" if kaldirilsin else "Ambar Agent telefonda bırakılıyor")
        kaldirildi = ag.bitir(kaldir=kaldirilsin)
        print(f">>> Ambar Agent {'telefondan kaldırıldı' if kaldirildi else 'telefonda bırakıldı'}.")
    if notlar:
        (oturum / "agent" / "okunamayanlar.txt").write_text("\n".join(notlar) + "\n", encoding="utf-8")
    core.manifest_yaz(oturum, "agent", {"kayit_sayilari": sayilar, "agent_kaldirildi": kaldirildi,
                                        "kaldirma_istegi": "kaldırıldı" if kaldirilsin else "telefonda bırakıldı",
                                        "amac": "maskeli alanların açılması"}, baslangic=bas)
    core.manifest_bitir(oturum)
    core.sha_listesi(oturum)
    print(f"\nTAMAM: {oturum}")
    print("    İnceleme programını yenileyin: aynı cihazın eski yedeklerindeki maskeli hesap ve SIM")
    print("    kayıtları bu çıkarmayla çözülür.")
    return oturum


def agent_cek(hedef: Path, dosyalar: bool = False, kaldir_sor=None):
    """
    Android Agent ile çıkarma. Çıktı: <model>_agent_<zaman>/ (kayitlar/, agent/ham/, rehber_fotograflari/, mms_ekleri/).

    dosyalar=True ise telefondaki tüm dosyalar da çekilir (Android 11+ : telefonda kullanıcı onayı gerekir).
    """
    bas = core.simdi()
    model = core.cihaz_kontrol()
    oturum = hedef / f"{core.guvenli_ad(model)}_agent_{core.zaman_damgasi()}"
    k = oturum / "kayitlar"
    ham = oturum / "agent" / "ham"
    k.mkdir(parents=True, exist_ok=True)
    ham.mkdir(parents=True, exist_ok=True)
    sayilar, notlar = {}, []
    ag = Agent()
    print(">>> Ambar Agent telefona kuruluyor...")
    core.ilerleme(None, "Ambar Agent kuruluyor")
    ag.kur()
    try:
        print(">>> Ambar Agent başlatılıyor (telefonun kilidi açık olmalı)...")
        bilgi = ag.baslat()
        (oturum / "agent" / "bilgi.json").write_text(json.dumps(bilgi, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"    Bağlandı: {bilgi.get('marka')} {bilgi.get('model')} (Android {bilgi.get('android')})")
        core.ilerleme(2, "Agent: izinler")
        bilgi, eksik_kalan, izin_nasil = izinleri_sagla(ag, bilgi)
        elle_izin = izin_nasil == "kullanıcı onayı"       # elle verilen izinler kaldırmada silinir
        (oturum / "agent" / "bilgi.json").write_text(json.dumps(bilgi, ensure_ascii=False, indent=1),
                                                     encoding="utf-8")
        verilmeyen = [p.split(".")[-1] for p, v in bilgi.get("izinler", {}).items() if not v]
        dosya_izni = dosya_izni_nasil = None
        if dosyalar:
            # "Tüm dosyalara erişim" veri alınmadan önce istenir: kullanıcı en başta onaylar,
            # çıkarmanın sonunda izin ekranı bekleyerek vakit kaybedilmez.
            core.ilerleme(3, "Agent: dosya izni")
            dosya_izni, dosya_izni_nasil = izin_bekle(ag, 300)
            if dosya_izni:
                verilmeyen = [x for x in verilmeyen if x != "MANAGE_EXTERNAL_STORAGE"]
        else:   # dosya çıkarılmıyorsa bu izin gerekmez, uyarı olarak gösterilmez
            verilmeyen = [x for x in verilmeyen if x != "MANAGE_EXTERNAL_STORAGE"]
        if verilmeyen:
            print(f"    UYARI: verilmeyen izinler: {', '.join(verilmeyen)}")

        def sorgu(ad, uri, yuzde):
            core.ilerleme(yuzde, f"Agent: {ad}")
            s = ag.json(f"sorgu {uri}")
            if _hata_mi(s):
                notlar.append(f"{ad}: {s[0]['_hata']}")
                print(f"    {ad:<14} OKUNAMADI ({s[0]['_hata'][:80]})")
                return None
            _jsonl(ham / f"{ad}.jsonl", s)
            print(f"    {ad:<14} {len(s)} kayıt")
            return s

        # --- rehber
        veri = sorgu("rehber_veri", "content://com.android.contacts/data", 5)
        ham_kisi = sorgu("rehber_ham", "content://com.android.contacts/raw_contacts", 10)
        if veri is not None:
            rehber = rehber_olustur(veri, ham_kisi or [], oturum, ag)
            (k / "rehber.json").write_text(json.dumps(rehber, ensure_ascii=False, indent=1), encoding="utf-8")
            sayilar["rehber"] = len(rehber)
            print(f"    {'rehber':<14} {len(rehber)} kişi")
        # --- takvim
        takvimler = sorgu("takvimler", "content://com.android.calendar/calendars", 25)
        etkinlik = sorgu("etkinlikler", "content://com.android.calendar/events", 28)
        katilimci = sorgu("katilimcilar", "content://com.android.calendar/attendees", 31)
        hatirlatma = sorgu("hatirlatmalar", "content://com.android.calendar/reminders", 33)
        if etkinlik is not None:
            t = takvim_olustur(takvimler or [], etkinlik, katilimci or [], hatirlatma or [])
            (k / "takvim.json").write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
            sayilar["takvim"] = len(t)
        # --- çağrı / SMS / MMS (adb'deki ile aynı alan adları; inceleme programı doğrudan okur)
        for ad, uri, dosya, y in (("cagrilar", "content://call_log/calls", "cagrilar.json", 40),
                                  ("sms", "content://sms", "sms.json", 50)):
            s = sorgu(ad, uri, y)
            if s is not None:
                (k / dosya).write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
                sayilar[ad] = len(s)
        mms = sorgu("mms", "content://mms", 60)
        parcalar = sorgu("mms_parcalar", "content://mms/part", 62)
        if mms is not None:
            m = mms_olustur(mms, parcalar or [], oturum, ag)
            (k / "mms.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
            sayilar["mms"] = len(m)
        # --- uygulamalar (gerçek ad + simge), hesaplar, bluetooth
        core.ilerleme(80, "Agent: uygulamalar")
        uyg = ag.json("uygulamalar")
        simge = k / "simgeler"
        simge.mkdir(exist_ok=True)
        etiket = {}
        for u in uyg:
            b = _b64(u.pop("simge", None))
            if b:
                (simge / f"{u['paket']}.png").write_bytes(b)
            if u.get("ad"):
                etiket[u["paket"]] = u["ad"]
        (simge / "etiketler.json").write_text(json.dumps(etiket, ensure_ascii=False, indent=1), encoding="utf-8")
        _jsonl(ham / "uygulamalar.jsonl", uyg)
        print(f"    {'uygulamalar':<14} {len(uyg)} paket (ad ve simge)")
        core.uygulamalari_al(k)                         # inceleme tablosu için pm listeleri ve kurulum tarihleri
        for ad in ("hesaplar", "bluetooth"):
            s = ag.json(ad)
            if _hata_mi(s):
                notlar.append(f"{ad}: {s[0]['_hata'][:120]}")
                continue
            if ad == "hesaplar":
                # AccountManager'ın göremediği hesaplar sağlayıcı satırlarından tamamlanır
                ek = saglayici_hesaplari(ham_kisi, takvimler, etkinlik)
                var = {(x.get("ad", "").lower(), x.get("tur", "")) for x in s}
                yeni = [e for e in ek if (e["ad"].lower(), e["tur"]) not in var]
                s = s + yeni
                if yeni:
                    print(f"    {'hesaplar':<14} {len(s)} ({len(yeni)} tanesi rehber/takvim sağlayıcısından)")
                else:
                    print(f"    {'hesaplar':<14} {len(s)}")
            else:
                print(f"    {ad:<14} {len(s)}")
            (oturum / "agent" / f"{ad}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1),
                                                         encoding="utf-8")
        core.hesaplari_al(k)

        # --- Oxygen Android Agent ile aynı kapsam: tarayıcı, sözlük, medya üstverisi, RCS, Wi-Fi, ayarlar
        for ad, fn, dosya, yuzde in (("tarayici", tarayici_oku, "tarayici.json", 84),
                                     ("sozluk", sozluk_oku, "sozluk.json", 86),
                                     ("medya", medya_oku, "medya.json", 88),
                                     ("rcs", rcs_oku, "rcs.json", 90),
                                     ("notlar", not_oku, None, 91),
                                     ("wifi", wifi_oku, "wifi.json", 92),
                                     ("sim_agent", sim_oku, "sim_agent.json", 93),
                                     ("ayarlar", ayarlar_oku, None, 93)):
            core.ilerleme(yuzde, f"Agent: {ad}")
            try:
                kayit = fn(ag, ham, notlar)
            except AgentHatasi:
                raise
            except Exception as e:
                notlar.append(f"{ad}: {type(e).__name__}: {e}")
                print(f"    {ad:<14} OKUNAMADI ({e})")
                continue
            if ad == "notlar" and kayit:
                core.notlari_yaz([{"metin": n["metin"],
                                   "olusturma": core._ms_tarih(n["olusturma"]) if n.get("olusturma") else "",
                                   "degistirme": core._ms_tarih(n["degistirme"]) if n.get("degistirme") else "",
                                   "_sira": n.get("degistirme") or 0} for n in kayit], oturum / "notlar")
            elif dosya and kayit:
                (k / dosya).write_text(json.dumps(kayit, ensure_ascii=False, indent=1), encoding="utf-8")
            sayilar[ad] = len(kayit)
            print(f"    {ad:<14} {len(kayit)} kayıt")

        if dosyalar:
            sayilar["dosyalar"] = dosyalari_cek(ag, oturum, izin=dosya_izni,
                                                izin_nasil=dosya_izni_nasil)
            hatalar = []
            core.ilerleme(None, "Agent: APK dosyaları")
            sayilar["apk"] = apk_cek(ag, oturum, uyg, hatalar)
            print(f"    {'apk':<14} {sayilar['apk']} dosya")
            if hatalar:
                with open(oturum / "cekilemeyenler.txt", "a", encoding="utf-8") as f:
                    f.write("\n".join(hatalar) + "\n")
    finally:
        kaldirilsin = _kaldirilsin_mi(kaldir_sor, oneri=not elle_izin)
        core.ilerleme(95, "Ambar Agent kaldırılıyor" if kaldirilsin else "Ambar Agent telefonda bırakılıyor")
        kaldirildi = ag.bitir(kaldir=kaldirilsin)
        if not kaldirilsin:
            print(">>> Ambar Agent telefonda BIRAKILDI (isteğiniz üzerine). Telefondan kaldırmak için: "
                  "Ayarlar > Uygulamalar > Ambar Agent > Kaldır, ya da yöntem sayfasındaki kaldırma kartı.")
        else:
            print(f">>> Ambar Agent {'telefondan kaldırıldı' if kaldirildi else 'KALDIRILAMADI - telefondan elle kaldırın'}.")
    if notlar:
        (oturum / "agent" / "okunamayanlar.txt").write_text("\n".join(notlar) + "\n", encoding="utf-8")
    core.manifest_yaz(oturum, "agent", {"kayit_sayilari": sayilar, "agent_kaldirildi": kaldirildi,
                                        "kaldirma_istegi": "kaldırıldı" if kaldirilsin else "telefonda bırakıldı",
                                        "elle_kurulum": bool(getattr(ag, "elle_kuruldu", False)),
                                        "telefona_yazilan": ELLE_APK if getattr(ag, "elle_kuruldu", False) else None},
                      baslangic=bas)
    core.manifest_bitir(oturum)
    core.sha_listesi(oturum)
    print(f"\nTAMAM: {oturum}")
    return oturum


MIME = "vnd.android.cursor.item/"
HESAP_TURU = {"com.google": "Google", "vnd.sec.contact.phone": "Telefon", "vnd.sec.contact.sim": "SIM",
              "vnd.sec.contact.sim2": "SIM 2", "com.android.localphone": "Telefon", "com.android.contacts.sim": "SIM",
              "com.xiaomi": "Xiaomi", "com.whatsapp": "WhatsApp", "com.whatsapp.w4b": "WhatsApp Business",
              "org.telegram.messenger": "Telegram", "com.viber.voip": "Viber", "com.samsung.android.coreapps": "Samsung",
              "com.osp.app.signin": "Samsung hesabı", "com.huawei.hwid": "Huawei", "": "Telefon"}


def rehber_olustur(veri, ham_kisi, oturum: Path, ag: Agent):
    """ContactsContract.Data satırları -> kişi listesi (numaralar, e-postalar, kurum, adres, not, fotoğraf...)."""
    hesap = {r.get("_id"): (r.get("account_type") or "", r.get("account_name") or "") for r in ham_kisi}
    silinmis = {r.get("_id") for r in ham_kisi if r.get("deleted") == "1"}
    kisiler = {}
    foto_klasor = oturum / "rehber_fotograflari"
    for r in veri:
        cid = r.get("contact_id") or r.get("raw_contact_id")
        k = kisiler.setdefault(cid, {"id": cid, "ad": r.get("display_name") or "", "numaralar": [], "epostalar": [],
                                     "kurum": "", "adres": [], "not": "", "dogum_gunu": "", "web": [],
                                     "hesaplar": set(), "favori": r.get("starred") == "1",
                                     "son_iletisim": r.get("last_time_contacted"), "iletisim_sayisi": r.get("times_contacted"),
                                     "silinmis": False, "foto": None})
        t = (r.get("mimetype") or "").replace(MIME, "")
        if r.get("raw_contact_id") in hesap:
            ht, ha = hesap[r["raw_contact_id"]]
            tur = HESAP_TURU.get(ht, ht)
            k["hesaplar"].add(f"{ha} ({tur})" if ha and ha != ht and "contact" not in ha else tur or "Telefon")
        if r.get("raw_contact_id") in silinmis:
            k["silinmis"] = True
        if t == "phone_v2" and r.get("data1"):
            if r["data1"] not in k["numaralar"]:
                k["numaralar"].append(r["data1"])
        elif t == "email_v2" and r.get("data1"):
            k["epostalar"].append(r["data1"])
        elif t == "organization":
            k["kurum"] = " - ".join(x for x in (r.get("data1"), r.get("data4")) if x)
        elif t == "postal-address_v2" and r.get("data1"):
            k["adres"].append(r["data1"])
        elif t == "note" and r.get("data1"):
            k["not"] = r["data1"]
        elif t == "website" and r.get("data1"):
            k["web"].append(r["data1"])
        elif t == "contact_event" and r.get("data1") and r.get("data2") == "3":
            k["dogum_gunu"] = r["data1"]
        elif t == "photo" and not k["foto"]:
            b = None
            try:
                b = ag.akis(f"content://com.android.contacts/contacts/{cid}/display_photo")     # tam boy
            except Exception:
                pass
            b = b or _b64(r.get("data15"))                                                       # küçük resim
            if b:
                foto_klasor.mkdir(parents=True, exist_ok=True)
                (foto_klasor / f"{cid}.jpg").write_bytes(b)
                k["foto"] = f"rehber_fotograflari/{cid}.jpg"
    out = []
    for k in kisiler.values():
        k["hesaplar"] = sorted(k["hesaplar"])
        out.append(k)
    return sorted(out, key=lambda x: (x["ad"] or "").casefold())


def takvim_olustur(takvimler, etkinlikler, katilimcilar, hatirlatmalar):
    ad = {r.get("_id"): (r.get("calendar_displayName") or r.get("name") or "", r.get("account_name") or "")
          for r in takvimler}
    kat, hat = {}, {}
    for r in katilimcilar:
        kat.setdefault(r.get("event_id"), []).append(
            " ".join(x for x in (r.get("attendeeName"), f"<{r['attendeeEmail']}>" if r.get("attendeeEmail") else None) if x))
    for r in hatirlatmalar:
        hat.setdefault(r.get("event_id"), []).append(f"{r.get('minutes')} dk önce")
    out = []
    for r in etkinlikler:
        t, h = ad.get(r.get("calendar_id"), ("", ""))
        out.append({"id": r.get("_id"), "baslik": r.get("title"), "baslangic": r.get("dtstart"), "bitis": r.get("dtend"),
                    "tum_gun": r.get("allDay") == "1", "konum": r.get("eventLocation"), "aciklama": r.get("description"),
                    "takvim": f"{t} ({h})" if h and h != t else t, "duzenleyen": r.get("organizer"),
                    "tekrar": r.get("rrule"), "silinmis": r.get("deleted") == "1",
                    "katilimcilar": kat.get(r.get("_id"), []), "hatirlatmalar": hat.get(r.get("_id"), [])})
    return out


def mms_olustur(mms, parcalar, oturum: Path, ag: Agent):
    """MMS + metin parçaları + ekler (mms_ekleri/ klasörüne) + adresler (gönderen/alıcılar)."""
    metin, ekler = {}, {}
    klasor = oturum / "mms_ekleri"
    for p in parcalar:
        mid, ct = p.get("mid"), (p.get("ct") or "").lower()
        if ct == "text/plain":
            if p.get("text"):
                metin.setdefault(mid, []).append(p["text"])
        elif ct != "application/smil" and p.get("_id"):
            b = ag.akis(f"content://mms/part/{p['_id']}")
            if b:
                ad = core.guvenli_ad(p.get("name") or p.get("cl") or p.get("fn") or f"ek_{p['_id']}")
                klasor.mkdir(parents=True, exist_ok=True)
                hedef = klasor / f"{mid}_{p['_id']}_{ad}"
                if "." not in ad:
                    uz = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "video/mp4": ".mp4",
                          "audio/amr": ".amr", "text/x-vcard": ".vcf"}.get(ct, "")
                    hedef = hedef.with_name(hedef.name + uz)
                hedef.write_bytes(b)
                ekler.setdefault(mid, []).append(hedef.relative_to(oturum).as_posix())
    out = []
    for m in mms:
        mid = m.get("_id")
        adres = ag.json(f"sorgu content://mms/{mid}/addr")
        kimden = [a.get("address") for a in adres if a.get("type") == "137" and a.get("address") != "insert-address-token"]
        kime = [a.get("address") for a in adres if a.get("type") in ("151", "130", "129")]
        m["body"] = "\n".join(metin.get(mid, []))
        m["address"] = ", ".join(x for x in (kimden if m.get("msg_box") == "1" else kime) if x) or None
        m["ekler"] = ekler.get(mid, [])
        out.append(m)
    return out
