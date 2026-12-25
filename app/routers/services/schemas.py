from pydantic import BaseModel
from typing import Optional
from datetime import datetime
from pydantic import BaseModel, model_validator
from typing import Optional, Self


class ProcessDay(BaseModel):
    filter_number: Optional[int] = None


class ProcessDayService(ProcessDay):
    date: datetime


class ProcessPeriodService(ProcessDay):
    date_from: datetime
    date_to: datetime

    @model_validator(mode="after")
    def validate_period(self) -> Self:
        from_aware = self.date_from.utcoffset() is not None
        to_aware = self.date_to.utcoffset() is not None

        if from_aware != to_aware:
            raise ValueError(
                "Both dates must use the same timezone awareness"
            )

        if self.date_from >= self.date_to:
            raise ValueError(
                "date_from must be earlier than date_to"
            )

        return self
