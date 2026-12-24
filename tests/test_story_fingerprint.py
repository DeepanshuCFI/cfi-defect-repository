"""The fingerprint that decides whether a fetched story is a copy of one we have."""
from pipeline.fetch import _WORDS, hamming, is_content_duplicate, simhash_hex

KARNAL = ("करनाल के घरौंडा में सड़क हादसे में बजाज फाइनेंस कर्मचारी की मौत हो गई। वह बाइक पर अपने गांव रसूलपुर "
          "लौट रहा था, तभी तेज रफ्तार ट्रक ने उसे टक्कर मार दी। पुलिस ने अज्ञात चालक के खिलाफ मामला दर्ज किया है।")
KAITHAL = ("कैथल में नेशनल हाईवे पर ट्रक चालक के अचानक ब्रेक लगाने से पीछे आ रही कार ट्रक में जा घुसी। हादसे में कार चालक "
           "की मौके पर ही मौत हो गई। राहगीरों ने शव को कार से बाहर निकाला और पुलिस को सूचना दी।")
POND = ("बेरी के माजरा गांव में शनिवार दोपहर तीन सगी बहनें तालाब में डूब गईं। ग्रामीणों ने तीनों को बाहर निकाला और "
        "अस्पताल पहुंचाया, जहां डॉक्टरों ने उन्हें मृत घोषित कर दिया। गांव में शोक की लहर है।")


def test_hindi_words_stay_whole():
    assert _WORDS.findall("सड़क हादसे में दो युवकों की मौत।") == ["सड़क", "हादसे", "में", "दो", "युवकों", "की", "मौत"]
    assert _WORDS.findall("சாலை விபத்து") == ["சாலை", "விபத்து"]
    assert _WORDS.findall("nh-48 pothole, two hurt.") == ["nh", "48", "pothole", "two", "hurt"]


def test_different_hindi_stories_are_not_copies():
    h = [simhash_hex(t) for t in (KARNAL, KAITHAL, POND)]
    assert min(hamming(h[0], h[1]), hamming(h[0], h[2]), hamming(h[1], h[2])) > 10
    assert not is_content_duplicate(h[2], h[:2])


def test_the_same_hindi_story_is_still_a_copy():
    assert is_content_duplicate(simhash_hex(KARNAL), [simhash_hex(KARNAL)])
    long = " ".join([KARNAL, KAITHAL, POND] * 2)
    assert is_content_duplicate(simhash_hex("अपडेट " + long), [simhash_hex(long)])


def test_english_fingerprints_do_not_change():
    assert simhash_hex("Two killed as car rams truck on NH-48 near Gurugram") == format(
        __import__("simhash").Simhash("two killed as car rams truck on nh 48 near gurugram".split()).value, "016x")
