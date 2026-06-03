import json
import random
import math
import asyncio
import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes
from datetime import datetime

# Load questions (prefer the expanded 350-question file if present)
qfile = 'questions_350.json' if os.path.exists('questions_350.json') else 'questions.json'
with open(qfile, 'r', encoding='utf-8') as f:
    QUESTIONS = json.load(f)

# Data structures
# quizzes: {chat_id: {participants: {user_id: score}, current_question: int, questions: [], active: bool}}
QUIZZES = {}
# overall_scores: {chat_id: {user_id: {score: int, name: str}}}
OVERALL_SCORES = {}

# How long a question stays active (seconds) before revealing the correct answer
QUESTION_TIMEOUT = 10
# How many questions per round
ROUND_SIZE = 20

# Load overall scores from file
def load_scores():
    global OVERALL_SCORES
    try:
        with open('scores.json', 'r', encoding='utf-8') as f:
            OVERALL_SCORES = json.load(f)
    except FileNotFoundError:
        OVERALL_SCORES = {}

def save_scores():
    with open('scores.json', 'w', encoding='utf-8') as f:
        json.dump(OVERALL_SCORES, f, ensure_ascii=False, indent=2)

load_scores()

async def start_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start a new quiz in the group"""
    chat_id = update.effective_chat.id
    
    if chat_id in QUIZZES and QUIZZES[chat_id]['active']:
        await update.message.reply_text("Викторина уже идет! Подождите окончания.")
        return
    
    # Determine number of full rounds we can run (each round = ROUND_SIZE questions)
    total_questions = len(QUESTIONS)
    num_rounds = total_questions // ROUND_SIZE
    if num_rounds == 0:
        await update.message.reply_text(f"Недостаточно вопросов для раунда. Нужно как минимум {ROUND_SIZE} вопросов.")
        return

    total_used = num_rounds * ROUND_SIZE
    # Pick a non-repeating subset of questions for the whole quiz
    quiz_questions = random.sample(QUESTIONS, total_used)

    QUIZZES[chat_id] = {
        'participants': {},
        'current_question': 0,
        'questions': quiz_questions,
        'active': True,
        'question_message': None,
        'answered': set(),
        'correct_users': set(),
        'question_task': None,
        'join_message': None,
        'started': False,
        'total_rounds': num_rounds,
        'round_size': ROUND_SIZE
    }
    
    # Create join button
    keyboard = [[InlineKeyboardButton("Присоединиться к викторине 🎯", callback_data=f"join_{chat_id}")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Send join message and save its id so we can edit it when users join
    join_text = (
        "🎉 **НАЧИНАЕМ ВИКТОРИНУ ПО ФОНЕТИКЕ!**\n\n"
        f"Раунд: {ROUND_SIZE} вопросов. Доступно раундов: {num_rounds}.\n"
        "Нажмите кнопку ниже, чтобы присоединиться к игре.\n"
        f"Для старта нужно не менее 5 игроков. (Текущее число: 0)"
    )

    join_message = await update.message.reply_text(
        join_text,
        reply_markup=reply_markup,
        parse_mode='Markdown'
    )

    QUIZZES[chat_id]['join_message'] = join_message.message_id

async def join_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle join button click"""
    query = update.callback_query
    await query.answer()
    
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    user_name = update.effective_user.first_name
    
    if chat_id not in QUIZZES or not QUIZZES[chat_id]['active']:
        await query.edit_message_text("Викторина не активна.")
        return
    
    if user_id in QUIZZES[chat_id]['participants']:
        await query.answer("Вы уже присоединились!")
        return
    
    QUIZZES[chat_id]['participants'][user_id] = {
        'score': 0,
        'name': user_name
    }
    
    participant_count = len(QUIZZES[chat_id]['participants'])
    await query.answer(f"{user_name} присоединился! Участников: {participant_count}")
    # Update the join message to show participants with profile links
    try:
        participants_text = []
        for uid, pdata in QUIZZES[chat_id]['participants'].items():
            # Telegram link to user
            participants_text.append(f"[{pdata['name']}](tg://user?id={uid})")

        new_text = (
            "🎉 **НАЧИНАЕМ ВИКТОРИНУ ПО ФОНЕТИКЕ!**\n\n"
            f"Раунд: {ROUND_SIZE} вопросов. Доступно раундов: {QUIZZES[chat_id]['total_rounds']}.\n"
            "Нажмите кнопку ниже, чтобы присоединиться к игре.\n"
            f"Текущее число участников: {participant_count}\n\n"
            f"Участники: {', '.join(participants_text)}"
        )

        # keep the join button while waiting for minimum players
        keyboard = [[InlineKeyboardButton("Присоединиться к викторине 🎯", callback_data=f"join_{chat_id}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=QUIZZES[chat_id]['join_message'],
            text=new_text,
            reply_markup=reply_markup,
            parse_mode='Markdown'
        )
    except Exception:
        pass

    # If we have enough participants, start the quiz
    if participant_count >= 5:
        # remove join button and mark started
        try:
            started_text = (
                "🎉 **Викторина началась!**\n\n"
                f"Раундов: {QUIZZES[chat_id]['total_rounds']}. Участников: {participant_count}\n\n"
                f"Участники: {', '.join(participants_text)}"
            )
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=QUIZZES[chat_id]['join_message'],
                text=started_text,
                parse_mode='Markdown'
            )
        except Exception:
            pass

        await start_question(context, chat_id)


async def _question_timeout(context: ContextTypes.DEFAULT_TYPE, chat_id: int, question_index: int, timeout: int):
    """Background task: wait `timeout` seconds then reveal and move on if question still active."""
    await asyncio.sleep(timeout)
    if chat_id not in QUIZZES:
        return
    quiz = QUIZZES[chat_id]
    # If the quiz progressed to another question, do nothing
    if not quiz['active'] or quiz['current_question'] != question_index:
        return

    await reveal_and_move_next(context, chat_id)

async def start_question(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Start asking a question"""
    if chat_id not in QUIZZES:
        return
    
    quiz = QUIZZES[chat_id]
    current_q = quiz['current_question']
    
    if current_q >= len(quiz['questions']):
        await end_quiz(context, chat_id)
        return
    
    question_data = quiz['questions'][current_q]
    quiz['answered'] = set()
    quiz['correct_users'] = set()
    # cancel previous task if any
    if quiz.get('question_task'):
        try:
            quiz['question_task'].cancel()
        except Exception:
            pass
    
    # Create keyboard with options
    keyboard = []
    for option in ['A', 'B', 'C', 'D']:
        if option in question_data['options']:
            keyboard.append([InlineKeyboardButton(
                f"{option}) {question_data['options'][option]}",
                callback_data=f"answer_{chat_id}_{option}"
            )])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Compute round/position
    total_rounds = quiz.get('total_rounds', 1)
    round_size = quiz.get('round_size', ROUND_SIZE)
    current_round = (current_q // round_size) + 1
    in_round = (current_q % round_size) + 1

    # Send question
    message = await context.bot.send_message(
        chat_id=chat_id,
        text=(f"📝 **Раунд {current_round}/{total_rounds} — Вопрос {in_round}/{round_size}**\n\n"
              f"{question_data['question']}\n\n"
              f"Выберите правильный ответ:"),
        reply_markup=reply_markup,
        parse_mode='Markdown'
    )
    
    quiz['question_message'] = message.message_id
    # Start timeout task so the question stays active for others
    quiz['question_task'] = asyncio.create_task(_question_timeout(context, chat_id, current_q, QUESTION_TIMEOUT))

async def handle_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle answer button click"""
    query = update.callback_query
    await query.answer()
    
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    user_name = update.effective_user.first_name
    
    if chat_id not in QUIZZES or not QUIZZES[chat_id]['active']:
        return
    
    quiz = QUIZZES[chat_id]
    
    # Check if user is a participant
    if user_id not in quiz['participants']:
        await query.answer("Вы не участвуете в викторине!")
        return
    
    # Check if already answered this question
    if user_id in quiz['answered']:
        await query.answer("Вы уже ответили на этот вопрос!")
        return
    
    # Extract answer
    callback_data = query.data
    answer = callback_data.split('_')[-1]
    
    current_q = quiz['current_question']
    question_data = quiz['questions'][current_q]
    correct_answer = question_data['answer']
    
    quiz['answered'].add(user_id)
    # If correct, award point but DO NOT remove buttons so others can also answer
    if answer == correct_answer:
        quiz['participants'][user_id]['score'] += 1

        # Update overall score
        if chat_id not in OVERALL_SCORES:
            OVERALL_SCORES[chat_id] = {}

        if user_id not in OVERALL_SCORES[chat_id]:
            OVERALL_SCORES[chat_id][user_id] = {'score': 0, 'name': user_name}
        else:
            OVERALL_SCORES[chat_id][user_id]['name'] = user_name

        OVERALL_SCORES[chat_id][user_id]['score'] += 1
        save_scores()

        quiz['correct_users'].add(user_id)
        # Notify the user with a popup; keep the message with buttons for others
        await query.answer(text=f"✅ {user_name}, правильно! +1", show_alert=False)
    else:
        await query.answer(text="❌ Неверно!", show_alert=False)

    # If everyone answered, reveal the answer early and move on
    if len(quiz['answered']) >= max(1, len(quiz['participants'])):
        # cancel timeout task
        if quiz.get('question_task'):
            try:
                quiz['question_task'].cancel()
            except Exception:
                pass
            quiz['question_task'] = None

        await reveal_and_move_next(context, chat_id)


async def reveal_and_move_next(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Reveal the correct answer (bold it) and move to the next question."""
    if chat_id not in QUIZZES:
        return

    quiz = QUIZZES[chat_id]
    current_q = quiz['current_question']
    if current_q >= len(quiz['questions']):
        await end_quiz(context, chat_id)
        return

    question_data = quiz['questions'][current_q]
    correct_answer = question_data['answer']

    # Build text with correct option bolded
    options_text = []
    for opt_key in ['A', 'B', 'C', 'D']:
        if opt_key in question_data['options']:
            opt_text = question_data['options'][opt_key]
            if opt_key == correct_answer:
                options_text.append(f"**{opt_key}) {opt_text}**")
            else:
                options_text.append(f"{opt_key}) {opt_text}")

    reveal_text = (
        f"📝 **Вопрос {current_q + 1}/{len(quiz['questions'])}**\n\n"
        f"{question_data['question']}\n\n"
        f"{chr(10).join(options_text)}\n\n"
        f"Правильный ответ: {correct_answer}) {question_data['options'][correct_answer]}"
    )

    # Edit the original question message to show the bolded correct answer and remove buttons
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=quiz['question_message'],
            text=reveal_text,
            parse_mode='Markdown'
        )
    except Exception:
        # ignore edit errors
        pass

    # Announce who answered correctly (if any)
    if quiz['correct_users']:
        names = [quiz['participants'].get(uid, {}).get('name', 'User') for uid in quiz['correct_users']]
        await context.bot.send_message(chat_id=chat_id, text=f"✅ Правильно ответили: {', '.join(names)}")
    else:
        await context.bot.send_message(chat_id=chat_id, text=f"ℹ️ Никто не ответил правильно. Правильный ответ: {correct_answer}) {question_data['options'][correct_answer]}")

    # Move to next question
    quiz['current_question'] += 1
    quiz['question_task'] = None
    # small pause before next question
    await asyncio.sleep(1)
    await start_question(context, chat_id)

async def end_quiz(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """End the quiz and show results"""
    if chat_id not in QUIZZES:
        return
    
    quiz = QUIZZES[chat_id]
    quiz['active'] = False
    # cancel any running question task
    try:
        if quiz.get('question_task'):
            quiz['question_task'].cancel()
    except Exception:
        pass
    
    # Sort participants by score
    sorted_participants = sorted(
        quiz['participants'].items(),
        key=lambda x: x[1]['score'],
        reverse=True
    )
    
    # Get top 15
    top_15 = sorted_participants[:15]
    
    # Create results message
    results_text = "🏆 **РЕЗУЛЬТАТЫ ВИКТОРИНЫ** 🏆\n\n"
    
    for i, (user_id, data) in enumerate(top_15, 1):
        medal = ""
        if i == 1:
            medal = "🥇"
        elif i == 2:
            medal = "🥈"
        elif i == 3:
            medal = "🥉"
        else:
            medal = f"{i}."
        
        results_text += f"{medal} {data['name']} - {data['score']} очков\n"
    
    if len(sorted_participants) > 15:
        results_text += f"\n... и еще {len(sorted_participants) - 15} участников"
    
    results_text += "\n\n🎉 Спасибо за участие!"
    
    await context.bot.send_message(chat_id=chat_id, text=results_text, parse_mode='Markdown')
    
    # Try to edit join message to indicate quiz ended
    try:
        if quiz.get('join_message'):
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=quiz['join_message'],
                text="🎉 Викторина завершена.",
                parse_mode='Markdown'
            )
    except Exception:
        pass

    # Clean up
    del QUIZZES[chat_id]


async def stop_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Force-stop an active quiz in the group"""
    chat_id = update.effective_chat.id
    if chat_id not in QUIZZES or not QUIZZES[chat_id]['active']:
        await update.message.reply_text("Нет активной викторины.")
        return

    quiz = QUIZZES[chat_id]
    # cancel background task if exists
    try:
        if quiz.get('question_task'):
            quiz['question_task'].cancel()
    except Exception:
        pass

    await update.message.reply_text("Останавливаю викторину и показываю результаты...")
    await end_quiz(context, chat_id)

async def sumtop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show overall leaderboard for the group"""
    chat_id = update.effective_chat.id
    
    if chat_id not in OVERALL_SCORES or not OVERALL_SCORES[chat_id]:
        await update.message.reply_text("📊 Пока нет данных об очках. Начните викторину!")
        return
    
    # Sort by score
    sorted_scores = sorted(
        OVERALL_SCORES[chat_id].items(),
        key=lambda x: x[1]['score'],
        reverse=True
    )
    
    # Create leaderboard
    leaderboard_text = "📊 **ОБЩИЙ РЕЙТИНГ ГРУППЫ** 📊\n\n"
    
    for i, (user_id, data) in enumerate(sorted_scores, 1):
        medal = ""
        if i == 1:
            medal = "🥇"
        elif i == 2:
            medal = "🥈"
        elif i == 3:
            medal = "🥉"
        else:
            medal = f"{i}."
        
        leaderboard_text += f"{medal} {data['name']} - {data['score']} очков\n"
    
    leaderboard_text += "\n💡 Используйте /quiz чтобы начать новую викторину!"
    
    await update.message.reply_text(leaderboard_text, parse_mode='Markdown')

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show help message"""
    help_text = """
🤖 **Команды бота:**

/quiz - Начать новую викторину
/sumtop - Показать общий рейтинг группы
/help - Показать эту справку

🎮 **Как играть:**
1. Введите /quiz чтобы начать викторину
2. Нажмите "Присоединиться к викторине"
3. Отвечайте на вопросы первыми!
4. В конце покажем топ-15 игроков
5. Используйте /sumtop чтобы увидеть общий рейтинг
"""
    await update.message.reply_text(help_text, parse_mode='Markdown')

def main():
    """Start the bot"""
    # Replace with your bot token
    TOKEN = "8553469449:AAF0jOsPmtn0ozOQL1VAlQvM-x926wrNqOI"
    
    # Create application
    application = Application.builder().token(TOKEN).build()
    
    # Add handlers
    application.add_handler(CommandHandler("quiz", start_quiz))
    application.add_handler(CommandHandler("stop", stop_quiz))
    application.add_handler(CommandHandler("sumtop", sumtop))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(join_quiz, pattern=r"^join_"))
    application.add_handler(CallbackQueryHandler(handle_answer, pattern=r"^answer_"))
    
    # Start the bot
    print("Бот запущен!")
    application.run_polling()

if __name__ == '__main__':
    main()
