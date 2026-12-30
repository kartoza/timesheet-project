from django.forms import ModelForm
from timesheet.models.profile import Profile


class ProfileForm(ModelForm):
    class Meta:
        model = Profile
        fields = '__all__'
