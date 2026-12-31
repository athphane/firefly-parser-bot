from pyrogram import filters
from app.firefly.firefly import DuplicateTransaction, FireflyApi
from decimal import Decimal
import asyncio
import logging
import os

from pyrogram.enums import ChatAction
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from app import AI_PROVIDER_NAME, FireflyParserBot, TELEGRAM_ADMINS
from app.models.parsed_transaction_message import ParsedTransactionMessage

from app.plugins.transaction_customization import TRANSACTION_ID_PREFIX, discard_user_contexts
from app.plugins.vendors import discard_vendor_contexts
from app.plugins.transaction_utils import (
    TransactionExtractionResult,
    extract_transaction_details_from_image,
    extract_transaction_details_from_text,
)

LOGS = logging.getLogger(__name__)


async def reply_to_duplicate(message: Message, error: DuplicateTransaction):
    link = FireflyApi().transaction_show_url(error.group_id)
    await message.reply(
        "This transaction is already in Firefly.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("View existing transaction", url=link)]]),
    )


def build_error_report(
    error_message: str,
    extraction_result: TransactionExtractionResult
) -> str:
    completion_data = extraction_result.completion_data or f"No completion was returned by {AI_PROVIDER_NAME}."
    sections = [error_message]
    if extraction_result.error:
        sections.append(f"Extraction error:\n{extraction_result.error}")
    sections.append(f"{AI_PROVIDER_NAME} completion data:\n{completion_data}")
    return "\n\n".join(sections)


async def reply_to_extraction_failure(message: Message, result: TransactionExtractionResult):
    LOGS.warning("%s", build_error_report("Extraction failed", result))
    await message.reply(
        result.user_message or (
            "I couldn’t read the transaction details. Please send the full bank message or a clearer receipt."
        ),
    )


def clear_reply_contexts(user_id: int):
    """Clear any existing reply contexts to prevent conflicts."""
    discard_vendor_contexts(user_id)
    discard_user_contexts(user_id)
    if hasattr(FireflyParserBot, '_incoming_money_contexts'):
        (FireflyParserBot._incoming_money_contexts or {}).pop(user_id, None)


@FireflyParserBot.on_message(filters.private & filters.text & filters.user(TELEGRAM_ADMINS), group=100)
async def incoming_transaction_message(_, message: Message):
    # Clear any vendor management reply contexts
    clear_reply_contexts(message.from_user.id)

    await message.reply_chat_action(ChatAction.TYPING)

    extraction_result = await asyncio.to_thread(
        extract_transaction_details_from_text,
        message.text,
    )
    json_decoded = extraction_result.details

    if json_decoded is None:
        await reply_to_extraction_failure(message, extraction_result)
        return

    LOGS.info("Parsed transaction details for text message %s", message.id)
    parsed_transaction_message = ParsedTransactionMessage(
        date=json_decoded['date'],
        time=json_decoded['time'],
        currency=json_decoded['currency'],
        amount=json_decoded['amount'],
        location=json_decoded['location'],
        reference_no=json_decoded['reference_no'],
        card=json_decoded.get('card'),
        approval_code=json_decoded.get('approval_code'),
        raw_transaction_message=message.text
    )

    try:
        response = await asyncio.to_thread(
            parsed_transaction_message.create_transaction_on_firefly,
        )
    except DuplicateTransaction as error:
        await reply_to_duplicate(message, error)
        return
    except Exception:
        LOGS.exception("Failed to create text transaction")
        await message.reply(
            "I couldn’t confirm that Firefly saved this transaction. Please check Firefly before sending it again.",
        )
        return

    # Prepare a concise reply with transaction details and a button link using Pyrogram's InlineKeyboardMarkup
    try:
        transaction = response['data']['attributes']['transactions'][0]
        transaction_id = response['data']['id']

        link = FireflyApi().transaction_show_url(transaction_id)

        details = (
            f"**Transaction created!**\n"
            f"**Description:** {transaction.get('description')}\n"
            f"**Amount:** {Decimal(str(transaction.get('amount'))):.2f} {transaction.get('currency_code')}\n"
            f"**Date & Time:** {transaction.get('date')}\n"
            f"**Destination:** {transaction.get('destination_name')}"
        )

        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔗 View in Firefly", url=link)],
            [InlineKeyboardButton("⚙️ Customize Transaction", callback_data=f"{TRANSACTION_ID_PREFIX}{transaction_id}")]
        ])

        await message.reply(
            details,
            reply_markup=markup,
        )
        return
    except Exception:
        LOGS.exception("Could not parse the created text transaction response")
        await message.reply(
            "Firefly accepted this transaction, but I couldn’t show its details here.",
        )
        return


@FireflyParserBot.on_message(filters.private & filters.photo & filters.user(TELEGRAM_ADMINS), group=100)
async def incoming_transfer_receipt(_, message: Message):
    # Clear any vendor management reply contexts
    clear_reply_contexts(message.from_user.id)

    await message.reply_chat_action(ChatAction.TYPING)

    path = await message.download()

    try:
        extraction_result = await asyncio.to_thread(
            extract_transaction_details_from_image,
            path,
        )
        json_decoded = extraction_result.details

        if json_decoded is None:
            await reply_to_extraction_failure(message, extraction_result)
            return

        LOGS.info("Parsed transaction details for photo message %s", message.id)
        parsed_transaction_message = ParsedTransactionMessage(
            date=json_decoded['date'],
            time=json_decoded['time'],
            currency=json_decoded['currency'],
            amount=json_decoded['amount'],
            location=json_decoded['location'],
            reference_no=json_decoded['reference_no']
        )

        try:
            response = await asyncio.to_thread(
                parsed_transaction_message.create_transaction_on_firefly,
                is_receipt=True,
                image_path=path,
            )
        except DuplicateTransaction as error:
            await reply_to_duplicate(message, error)
            return
        except Exception:
            LOGS.exception("Failed to create receipt transaction")
            await message.reply(
                "I couldn’t confirm that Firefly saved this transaction. Please check Firefly before sending it again.",
            )
            return

        # Prepare a concise reply with transaction details and a button link using Pyrogram's InlineKeyboardMarkup
        try:
            transaction = response['data']['attributes']['transactions'][0]
            transaction_id = response['data']['id']

            link = FireflyApi().transaction_show_url(transaction_id)

            details = (
                f"**Transaction created!**\n"
                f"**Description:** {transaction.get('description')}\n"
                f"**Amount:** {Decimal(str(transaction.get('amount'))):.2f} {transaction.get('currency_code')}\n"
                f"**Date & Time:** {transaction.get('date')}\n"
                f"**Destination:** {transaction.get('destination_name')}"
            )

            markup = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔗 View in Firefly", url=link)],
                [InlineKeyboardButton("⚙️ Customize Transaction", callback_data=f"{TRANSACTION_ID_PREFIX}{transaction_id}")]
            ])

            await message.reply(
                details,
                reply_markup=markup,
            )
        except Exception:
            LOGS.exception("Could not parse the created photo transaction response")
            await message.reply(
                "Firefly accepted this transaction, but I couldn’t show its details here.",
            )
    finally:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
