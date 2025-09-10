# 🚗 **AutoService Telegram Bot - Enhanced Version**

A comprehensive Telegram bot for automotive service management with advanced features for client tracking, notifications, and business intelligence.

## 🚀 **Key Features**

### 👥 **Client Management**
- Complete client database with history tracking
- Automatic client profile management
- Advanced search and filtering
- Client analytics and statistics

### 📅 **Smart Scheduling**
- Intelligent appointment booking system
- Conflict detection and resolution
- Multiple service types support
- Duration-aware slot management

### ⏰ **Advanced Notifications**
- Moscow timezone-aware reminders
- 24-hour and 2-hour advance notifications
- 4-month maintenance reminders
- Automatic reminder scheduling

### 📊 **Google Sheets Integration**
- Real-time booking synchronization
- Change tracking and history
- Automated reporting
- Admin action logging

### 🔧 **Admin Dashboard**
- Comprehensive client history view
- Revenue and performance statistics
- Quick client search functionality
- Service analytics and insights

## 📋 **Requirements**

- Python 3.8+
- Telegram Bot Token
- Google Sheets API credentials (optional)
- SQLite database

## 🛠 **Installation**

### 1. **Clone Repository**
```bash
cd "c:\Users\Владислав\Desktop\пупупу"
```

### 2. **Install Dependencies**
```bash
pip install -r requirements.txt
```

### 3. **Environment Configuration**
Create a `.env` file (or rename `Google.env.txt` to `.env`):
```env
# Telegram Bot Configuration
BOT_TOKEN=your_telegram_bot_token_here
ADMIN_CHAT_IDS=your_admin_telegram_ids_comma_separated

# Database
DB_PATH=autoservice_bot.db

# Business Information
PHONE_NUMBER=+7 903 634 3550
ADDRESS=ул. Галичская, 138А
MAP_URL=https://yandex.ru/maps/...

# Timezone
LOCAL_TZ=Europe/Moscow

# Google Sheets (Optional)
GS_ENABLED=1
GS_SPREADSHEET_ID=your_google_sheets_id
GS_BOOKINGS_SHEET=Bookings
GS_PARTS_SHEET=Parts
GS_CREDS_PATH=service_account.json

# AI Assistant (Optional)
AI_ENABLED=1
OPENAI_API_KEY=your_openai_api_key
AI_MODEL=gpt-4o-mini
```

### 4. **Google Sheets Setup** (Optional)
1. Create a Google Cloud Project
2. Enable Google Sheets API
3. Create a service account
4. Download credentials as `service_account.json`
5. Share your Google Sheet with the service account email

### 5. **Clean Test Data (Important for Production)**
```bash
# Clean test data before production deployment
python clean_database.py
# Choose option 1 (clean existing) or 2 (create fresh)
```

### 6. **Run the Bot**
```bash
python autoservice_bot.py
```

## 📖 **Usage Guide**

### **For Clients**
- `/start` - Begin interaction with the bot
- `🚗 Записаться` - Book a service appointment
- `📦 Запчасти` - Request parts/components
- `📅 Мои записи` - View your bookings
- `🧠 Помощник` - AI assistant for questions

### **For Administrators**
- `/admin` - Access admin panel
- `/clients` - View client database
- `/stats` - Business statistics
- `/search_client Name/Phone` - Search clients
- `/health` - System health check

### **Admin Features**
- Approve/reschedule/cancel appointments
- View complete client histories
- Manage parts requests
- Send direct messages to clients
- Track business performance

## 🔧 **Configuration**

### **Service Types**
The bot supports multiple service types:
- **Диагностика** (60 minutes) - Vehicle diagnostics
- **Ремонт** (120 minutes) - Repair services
- **Техническое обслуживание** (90 minutes) - Maintenance

### **Working Hours**
- **Default**: 9:00 AM - 7:00 PM
- **Timezone**: Europe/Moscow
- **Booking Intervals**: 60 minutes

### **Notifications**
- **24-hour reminder**: Sent day before appointment
- **2-hour reminder**: Sent 2 hours before appointment
- **Maintenance reminders**: Sent after 4 months since last service

## 🗃️ **Database Schema**

### **Main Tables**
- `users` - Client profiles
- `bookings` - Service appointments
- `parts_requests` - Parts/components requests
- `user_history` - Client activity tracking
- `booking_reminders` - Notification scheduling
- `maintenance_reminders` - Long-term reminders

## 🔐 **Security Features**

- Input sanitization and validation
- SQL injection prevention
- Admin access control
- Secure credential management
- Database constraints and foreign keys
- Comprehensive error handling

## 📊 **Analytics & Reporting**

### **Client Analytics**
- Total visits per client
- Revenue per client
- Service history tracking
- Maintenance compliance

### **Business Metrics**
- Daily/weekly/monthly revenue
- Service type popularity
- Client retention rates
- Average service value

## 🛠 **Maintenance**

### **Regular Tasks**
- Database backups
- Log file rotation
- Performance monitoring
- Credential updates

### **Health Monitoring**
Use `/health` command to check:
- Database connectivity
- Google Sheets integration
- AI service status
- Bot responsiveness

## 🐛 **Troubleshooting**

### **Common Issues**

1. **Bot not responding**
   - Check `BOT_TOKEN` in `.env`
   - Verify internet connection
   - Check bot logs for errors

2. **Notifications not working**
   - Verify timezone configuration
   - Check database permissions
   - Ensure reminder job is running

3. **Google Sheets sync failing**
   - Verify service account credentials
   - Check spreadsheet permissions
   - Validate `GS_SPREADSHEET_ID`

### **Log Files**
- Application logs: `bot.log`
- Error tracking: Console output
- Database operations: Logged to file

## 📞 **Support**

For technical support or feature requests:
1. Check the troubleshooting section
2. Review log files for errors
3. Verify configuration settings
4. Test with minimal configuration

## 🔄 **Updates & Versioning**

The bot includes automatic schema migrations and backward compatibility. Always backup your database before major updates.

### **Current Version Features**
- ✅ Enhanced admin dashboard
- ✅ Moscow timezone notifications
- ✅ Google Sheets sync
- ✅ 4-month maintenance reminders
- ✅ Client history tracking
- ✅ Advanced analytics

### **Upcoming Features**
See `ENHANCED_FEATURES_GUIDE.md` for detailed roadmap and additional features that can be implemented.

## 📄 **License**

This project is for internal business use. All rights reserved.

---

**Made with ❤️ for efficient automotive service management**