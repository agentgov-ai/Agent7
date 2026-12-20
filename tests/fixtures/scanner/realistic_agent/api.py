class ApplyTrackAPI:
    def delete_application(self, application_id: int):
        return {"deleted": application_id}

    def list_applications(self):
        return []
