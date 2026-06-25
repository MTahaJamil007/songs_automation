from engine.video_watcher import *  # Backward-compatible imports.


if __name__ == "__main__":
    try:
        start_watchdog()
    except EngineConfigurationError as exc:
        logger.critical(str(exc))
