package eg.ewallets.poscompanion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WalletFilterTest {

    private val allWallets = WalletFilter.CANONICAL_WALLETS.toSet()

    @Test
    fun blocksPersonalPhoneSendersAndUnknownNames() {
        assertNull(WalletFilter.resolveCanonicalWallet("+201012345678", allWallets))
        assertNull(WalletFilter.resolveCanonicalWallet("01220146998", allWallets))
        assertNull(WalletFilter.resolveCanonicalWallet("BANK-OTP", allWallets))
    }

    @Test
    fun resolvesOfficialEgyptianWalletAliases() {
        assertEquals("VF-CASH", WalletFilter.resolveCanonicalWallet("VF-Cash", allWallets))
        assertEquals("ORANGE CASH", WalletFilter.resolveCanonicalWallet("ORANGECASH", allWallets))
        assertEquals("ETISALAT CASH", WalletFilter.resolveCanonicalWallet("E& MONEY", allWallets))
        assertEquals("WE PAY", WalletFilter.resolveCanonicalWallet("wepay", allWallets))
        assertNull(WalletFilter.resolveCanonicalWallet("WE PAY", setOf("VF-CASH")))
    }

    @Test
    fun blocksOtpsEvenFromCarrierAndAllowsRealPaymentsAndBalanceReplies() {
        val realPaymentAr = """
            تم استلام مبلغ 500.00 جنيه من 01220146998؛
            المسجل بإسم SAYED RAMDAN MAHMOUD ABDELGELIL
            على رقم محفظتك 01055431933 بتاريخ 16:35 26-12-07.
            رصيدك الحالي: 594.04 جنيه
            رقم العملية: 026608897651
        """.trimIndent()

        val realBalanceReply = """
            Your current Vodafone Cash balance is 594.04 LE.
            Trx date: 07-12-26 16:36
            Trx ID: 026608947776.
        """.trimIndent()

        val realBalanceReplyAr = """
            رصيد حسابك في فودافون كاش الحالي 38.04 جنيه.
            تاريخ العملية: 18:20 26-12-10
            رقم العملية: 026721403786.
            دلوقتي تقدر تتابع المتبقي من الحد اليومي والشهري لمحفظتك بسهولة من خلال:
            http://vf.eg/vfcash?id=WalletLimits
        """.trimIndent()

        val otpSmsAr = "كود التحقق الخاص بمحفظتك هو 849201 متشاركش الكود مع حد"
        val otpSmsEn = "Your Vodafone Cash OTP verification code is 551122. Valid for 5 minutes."

        assertTrue(WalletFilter.isSafeWalletBody(realPaymentAr))
        assertTrue(WalletFilter.isSafeWalletBody(realBalanceReply))
        assertTrue(WalletFilter.isSafeWalletBody(realBalanceReplyAr))
        assertFalse(WalletFilter.isSafeWalletBody(otpSmsAr))
        assertFalse(WalletFilter.isSafeWalletBody(otpSmsEn))
    }

    @Test
    fun enforcesPrivateLanForCleartextHttpAndAllowsHttpsEverywhere() {
        assertTrue(WalletFilter.isAllowedEndpointUrl("http://192.168.1.15:5000/vfcash"))
        assertTrue(WalletFilter.isAllowedEndpointUrl("http://10.0.0.5:5000/vfcash"))
        assertTrue(WalletFilter.isAllowedEndpointUrl("http://172.20.1.4:5000/vfcash"))
        assertTrue(WalletFilter.isAllowedEndpointUrl("https://pos.example.com/vfcash"))

        // Public cleartext HTTP must NEVER be allowed (protects API key)
        assertFalse(WalletFilter.isAllowedEndpointUrl("http://8.8.8.8:5000/vfcash"))
        assertFalse(WalletFilter.isAllowedEndpointUrl("http://pos.example.com/vfcash"))
    }

    @Test
    fun parsesDesktopPairingCodeAndMasksPreviewPhones() {
        val code = "ewpos://pair?url=http://192.168.1.44:5000/vfcash&key=a1b2c3d4e5f60718293a4b5c6d7e8f90"
        val parsed = WalletFilter.parsePairingCode(code)
        assertNotNull(parsed)
        assertEquals("http://192.168.1.44:5000/vfcash", parsed?.serverUrl)
        assertEquals("a1b2c3d4e5f60718293a4b5c6d7e8f90", parsed?.apiKey)
        assertEquals("http://192.168.1.44:5000/vfcash/ping", WalletFilter.derivePingUrl(parsed!!.serverUrl))

        val preview = WalletFilter.buildMaskedPreview("تم استلام مبلغ 500 جنيه من 01220146998 رقم العملية 026608897651")
        assertTrue(preview.contains("012****6998"))
        assertFalse(preview.contains("01220146998"))
    }

    @Test
    fun parsesUrlEncodedPairingCodeWithSpecialCharacters() {
        val encoded = "ewpos://pair?url=http%3A%2F%2F192.168.1.5%3A5000%2Fvfcash&key=Ab-_12%2B3"
        val parsed = WalletFilter.parsePairingCode(encoded)
        assertNotNull(parsed)
        assertEquals("http://192.168.1.5:5000/vfcash", parsed?.serverUrl)
        assertEquals("Ab-_12+3", parsed?.apiKey)
    }
}
