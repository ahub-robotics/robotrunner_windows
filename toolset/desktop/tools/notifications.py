from toolset.desktop.catalog import register

register("Notifications", [
    ("desktop_list_notifications", "Lista notificaciones del sistema (en macOS solo con el Centro de "
     "notificaciones abierto).",
     "list-notifications {--app:app} {--text:text} {--limit:limit}",
     "app:str:o:App;text:str:o:Texto;limit:int:o:Máximo"),
])
register("Notifications", [
    ("desktop_notification_action", "Pulsa un botón de una notificación.",
     "notification-action {index} {action} --expected-app {app}",
     "index:int:r:Índice de desktop_list_notifications;action:str:r:Nombre del botón;app:str:r:App esperada"),
], effect="effect", headed=True)
