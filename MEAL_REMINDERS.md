# Meal reminder push notifications

Celery Beat checks active meal plans every minute. At 09:00 breakfast, 11:00 snacks,
14:00 lunch, and 21:00 dinner (Asia/Kolkata), it creates one in-app notification and
sends an FCM push for each assigned meal that the user has not added for that date.
The API, Celery worker, and Celery scheduler must all be running. With Docker Compose:

```powershell
docker compose up --build -d
```

When an admin approves a meal or requests changes, the backend also saves an in-app
notification and sends an FCM push to that user's registered devices.

Configure Firebase in both apps before expecting device push delivery:

1. Add the Firebase Android app config to `Kiya_Mobile/android/app/google-services.json`.
2. Add the Firebase iOS config to `Kiya_Mobile/ios/Runner/GoogleService-Info.plist` and
   enable APNs for the iOS app in Firebase.
3. Create a Firebase Admin service account and save it as
   `Kiya_API/firebase-service-account.json`. This credential is ignored by Git.
4. In the API `.env`, set
   `FIREBASE_SERVICE_ACCOUNT_FILE=/app/firebase-service-account.json` when using Docker
   Compose, or `FIREBASE_SERVICE_ACCOUNT_FILE=./firebase-service-account.json` locally.
5. Rebuild/restart the Flutter app and the API worker/scheduler after adding the config.

The mobile app also schedules local device reminders without Firebase, at 08:30 breakfast,
10:30 snacks, 13:30 lunch, and 20:30 dinner (Asia/Kolkata). It schedules the next 14 days
and cancels today's category reminder after it sees a matching meal entry. Users must allow
notifications on the device. Local reminders work while the app is closed, but the app
needs to sync with the server to cancel a reminder after a meal is added. Remote FCM
reminders at meal time require the Firebase configuration above.
