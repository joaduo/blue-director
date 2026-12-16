package com.bluesmart.recorder.blue

/**
 * One stored `merge_offer` record's inline merge-to-main offer — the
 * bubble payload a successful agent finish leaves in the conversation.
 * [blueId] keys the session merge endpoint; [offerId] is the offer
 * event's id — its timestamp is the offer's age, and the merge-status
 * endpoint needs it for the expiry check. [status] is what
 * `GET …/merge-status` last reported (pending/merged/gone/error/
 * expired/unknown); it starts "pending" and is derived, never stored.
 */
data class MergeOffer(
    val blueId: String,
    val dispatchId: String? = null,
    val checkout: String? = null,
    val checkoutName: String? = null,
    val offerId: Long = 0L,
    val status: String = "pending",
    val detail: String? = null,
)

/**
 * A `merge_offer` event's offer, or null — the record needs a
 * `blue_id` to key the session merge endpoint.
 */
internal fun mergeOfferFor(event: BusEvent): MergeOffer? {
    if (event.type != "merge_offer") return null
    val blueId = event.string("blue_id") ?: return null
    return MergeOffer(
        blueId = blueId,
        dispatchId = event.string("dispatch_id"),
        checkout = event.string("checkout"),
        checkoutName = event.string("checkout_name"),
        offerId = event.id ?: 0L,
    )
}
